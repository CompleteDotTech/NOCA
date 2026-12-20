// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package router

import (
	"errors"
	"fmt"
	"github.com/NVIDIA/NOCA/internal/inferenceendpoint"
	"net/url"
	"os"
	"path/filepath"
	"strings"

	"github.com/NVIDIA/NOCA/internal/credentials"
	"go.yaml.in/yaml/v3"
)

// ─── Types ────────────────────────────────────────────────────────────────────

// Config is the top-level router configuration.
type Config struct {
	Listen     string              `yaml:"listen"`
	PublicURL  string              `yaml:"public_url,omitempty"`
	Guardrails GuardrailsConfig    `yaml:"guardrails,omitempty"`
	Jev        JevConfig           `yaml:"jev,omitempty"`
	Routes     map[string]Route    `yaml:"routes"`
	Providers  map[string]Provider `yaml:"providers"`
}

// JevConfig controls the optional SystemOne adapter.
type JevConfig struct {
	Enabled     bool `yaml:"enabled"`
	AllowImages bool `yaml:"allow_images"`
}

// GuardrailsConfig configures the input check applied to chat and Responses requests.
// The Guardrails service must be independent of this router to avoid recursion.
type GuardrailsConfig struct {
	Enabled        bool   `yaml:"enabled"`
	URL            string `yaml:"url,omitempty"`
	ConfigID       string `yaml:"config_id,omitempty"`
	Model          string `yaml:"model,omitempty"`
	TimeoutSeconds int    `yaml:"timeout_seconds,omitempty"`
}

// Route describes how a named alias maps to a provider and model.
type Route struct {
	Provider   string `yaml:"provider"`
	Model      string `yaml:"model"`
	Capability string `yaml:"capability,omitempty"`
	Timeout    int    `yaml:"timeout"`
}

// Provider describes a backend AI provider.
type Provider struct {
	Type             string `yaml:"type"`
	BaseURL          string `yaml:"base_url,omitempty"`
	APIKeyEnv        string `yaml:"api_key_env,omitempty"`
	APIKeyRef        string `yaml:"api_key_ref,omitempty"`
	resolvedAPIKey   string
	credentialLoaded bool
}

// ─── Defaults ─────────────────────────────────────────────────────────────────

const (
	defaultListen  = inferenceendpoint.Listen
	defaultTimeout = 60
)

const (
	CapabilityChat   = "chat"
	CapabilityParser = "parser"
)

// defaultPublicURL derives the public URL that OpenShell should use to reach
// the loopback-only router. The container runtime must forward
// host.openshell.internal to the host loopback on the fixed port 8090.
func defaultPublicURL(_ string) string { return inferenceendpoint.BaseURL }

// defaultConfig returns a Config populated with default values.
func defaultConfig() Config {
	return Config{
		Listen:    defaultListen,
		Routes:    map[string]Route{},
		Providers: map[string]Provider{},
	}
}

// applyDefaults fills in zero-value fields with their defaults.
func (c *Config) applyDefaults() {
	if c.Listen == "" {
		c.Listen = defaultListen
	}
	if c.PublicURL == "" {
		c.PublicURL = defaultPublicURL(c.Listen)
	}
	if c.Routes == nil {
		c.Routes = map[string]Route{}
	}
	if c.Providers == nil {
		c.Providers = map[string]Provider{}
	}
	if c.Guardrails.Enabled && c.Guardrails.TimeoutSeconds == 0 {
		c.Guardrails.TimeoutSeconds = 5
	}
	// Apply default timeout to any route that has none set.
	for alias, r := range c.Routes {
		if r.Timeout == 0 {
			r.Timeout = defaultTimeout
		}
		if r.Capability == "" {
			r.Capability = CapabilityChat // default to chat capability
		}
		c.Routes[alias] = r
	}
}

// ─── Load / Save ──────────────────────────────────────────────────────────────

// LoadConfig reads a YAML config file from path. If the file does not exist it
// returns a default Config without error.
func LoadConfig(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		cfg := defaultConfig()
		cfg.applyDefaults()
		return cfg, nil
	}
	if err != nil {
		return Config{}, fmt.Errorf("read router config: %w", err)
	}

	var cfg Config
	if err := yaml.Unmarshal(data, &cfg); err != nil {
		return Config{}, fmt.Errorf("decode router config: %w", err)
	}

	cfg.applyDefaults()
	if err := cfg.validateEndpoint(); err != nil {
		return Config{}, err
	}
	return cfg, nil
}

// SaveConfig marshals cfg to YAML and writes it to path, creating any
// intermediate directories as needed.
func SaveConfig(path string, cfg Config) error {
	cfg.applyDefaults()
	if err := cfg.validateEndpoint(); err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return fmt.Errorf("create router config directory: %w", err)
	}

	data, err := yaml.Marshal(cfg)
	if err != nil {
		return fmt.Errorf("encode router config: %w", err)
	}

	if err := os.WriteFile(path, data, 0o600); err != nil {
		return fmt.Errorf("write router config: %w", err)
	}

	return nil
}

// FirstRouteAlias returns the name of an arbitrary route, or "" if none exist.
// Used as the default model when configuring OpenShell inference.
func (c *Config) FirstRouteAlias() string {
	for alias := range c.Routes {
		return alias
	}
	return ""
}

// ─── Validate ─────────────────────────────────────────────────────────────────

// Validate checks the internal consistency of the Config.
func (c *Config) Validate() error {
	if err := c.validateEndpoint(); err != nil {
		return err
	}
	if err := c.validateRoutes(); err != nil {
		return err
	}

	if err := validateProviders(c.Providers); err != nil {
		return err
	}

	return c.Guardrails.validate()
}

func (g GuardrailsConfig) validate() error {
	if !g.Enabled {
		return nil
	}
	guardrailsURL, err := url.Parse(g.URL)
	if err != nil || guardrailsURL == nil || (guardrailsURL.Scheme != "http" && guardrailsURL.Scheme != "https") || guardrailsURL.Host == "" || guardrailsURL.User != nil || guardrailsURL.RawQuery != "" || guardrailsURL.Fragment != "" {
		return fmt.Errorf("guardrails url must be an absolute HTTP(S) URL without credentials, query, or fragment")
	}
	if strings.TrimSpace(g.ConfigID) == "" || strings.TrimSpace(g.Model) == "" {
		return fmt.Errorf("guardrails config_id and model are required when enabled")
	}
	if g.TimeoutSeconds <= 0 {
		return fmt.Errorf("guardrails timeout_seconds must be positive")
	}
	return nil
}

// ─── CRUD ─────────────────────────────────────────────────────────────────────

// validProviderTypes is the set of accepted provider type values.
var validProviderTypes = map[string]bool{
	"nvidia":    true,
	"nvcf":      true,
	"openai":    true,
	"anthropic": true,
	"local":     true,
}

var validRouteCapabilities = map[string]bool{
	CapabilityChat:   true,
	CapabilityParser: true,
}

func validProviderTypesString() string {
	return "nvidia, nvcf, openai, anthropic, local"
}

func validRouteCapabilitiesString() string {
	return "chat, parser"
}

// AddRoute adds a new route to the config. If timeout is 0 the default (60) is
// used. Returns an error if the referenced provider does not exist.
func (c *Config) AddRoute(alias, providerName, model string, timeout int) error {
	return c.AddRouteWithOptions(alias, providerName, model, CapabilityChat, timeout)
}

// AddRouteWithOptions adds a new route with capability-specific fields.
func (c *Config) AddRouteWithOptions(alias, providerName, model, capability string, timeout int) error {
	if _, ok := c.Providers[providerName]; !ok {
		return fmt.Errorf("provider %q does not exist", providerName)
	}
	if capability == "" {
		capability = CapabilityChat
	}
	if !validRouteCapabilities[capability] {
		return fmt.Errorf("invalid route capability %q: must be one of %s", capability, validRouteCapabilitiesString())
	}
	if timeout == 0 {
		timeout = defaultTimeout
	}
	if c.Routes == nil {
		c.Routes = map[string]Route{}
	}
	c.Routes[alias] = Route{
		Provider:   providerName,
		Model:      model,
		Capability: capability,
		Timeout:    timeout,
	}
	return nil
}

// RemoveRoute removes a route by alias. Returns an error if the alias is not
// found.
func (c *Config) RemoveRoute(alias string) error {
	if _, ok := c.Routes[alias]; !ok {
		return fmt.Errorf("route %q not found", alias)
	}
	delete(c.Routes, alias)
	return nil
}

// AddProvider adds a new provider to the config. Returns an error if the type
// is not valid or if a provider with that name already exists.
func (c *Config) AddProvider(name, providerType, baseURL, apiKeyEnv string) error {
	if !validProviderTypes[providerType] {
		return fmt.Errorf("invalid provider type %q: must be one of %s", providerType, validProviderTypesString())
	}
	if c.Providers == nil {
		c.Providers = map[string]Provider{}
	}
	if _, ok := c.Providers[name]; ok {
		return fmt.Errorf("provider %q already exists", name)
	}
	c.Providers[name] = Provider{
		Type:      providerType,
		BaseURL:   baseURL,
		APIKeyEnv: apiKeyEnv,
	}
	return nil
}

// UpdateProvider updates fields on an existing provider. Only non-empty values
// are applied; empty strings leave the field unchanged. Returns an error if
// the provider does not exist or if the new type is invalid.
func (c *Config) UpdateProvider(name, providerType, baseURL, apiKeyEnv string) error {
	p, ok := c.Providers[name]
	if !ok {
		return fmt.Errorf("provider %q not found", name)
	}
	if providerType != "" {
		if !validProviderTypes[providerType] {
			return fmt.Errorf("invalid provider type %q: must be one of %s", providerType, validProviderTypesString())
		}
		p.Type = providerType
	}
	if baseURL != "" {
		p.BaseURL = baseURL
	}
	if apiKeyEnv != "" {
		p.APIKeyEnv = apiKeyEnv
		p.APIKeyRef = ""
	}
	c.Providers[name] = p
	return nil
}

// RemoveProvider removes a provider by name. Returns an error if the provider
// is still referenced by a route or if it does not exist.
func (c *Config) RemoveProvider(name string) error {
	if _, ok := c.Providers[name]; !ok {
		return fmt.Errorf("provider %q not found", name)
	}
	for alias, r := range c.Routes {
		if r.Provider == name {
			return fmt.Errorf("cannot remove provider %q: still referenced by route %q", name, alias)
		}
	}
	delete(c.Providers, name)
	return nil
}

func validateProviders(providers map[string]Provider) error {
	for name, p := range providers {
		if p.APIKeyRef != "" && (p.APIKeyEnv != "" || !credentials.ValidReference(p.APIKeyRef)) {
			return fmt.Errorf("provider %q has conflicting or invalid credential sources", name)
		}
		if !validProviderTypes[p.Type] {
			return fmt.Errorf("provider %q has unknown type %q: must be one of %s", name, p.Type, validProviderTypesString())
		}
		if p.Type == "local" && p.BaseURL == "" {
			return fmt.Errorf("provider %q has type \"local\" but base_url is not set", name)
		}
	}
	return nil
}

func (c *Config) validateEndpoint() error {
	if c.Listen != "" && c.Listen != inferenceendpoint.Listen {
		return fmt.Errorf("router listen must be %s (loopback only); correct router.yaml listen", inferenceendpoint.Listen)
	}
	if c.PublicURL != "" && c.PublicURL != inferenceendpoint.BaseURL {
		return fmt.Errorf("router public_url must be %s", inferenceendpoint.BaseURL)
	}
	return nil
}

func (c *Config) validateRoutes() error {
	for alias, r := range c.Routes {
		if _, ok := c.Providers[r.Provider]; !ok {
			return fmt.Errorf("route %q references unknown provider %q", alias, r.Provider)
		}
		capability := r.Capability
		if capability == "" {
			capability = CapabilityChat
		}
		if !validRouteCapabilities[capability] {
			return fmt.Errorf("route %q has unknown capability %q: must be one of %s", alias, r.Capability, validRouteCapabilitiesString())
		}
		if r.Timeout < 0 {
			return fmt.Errorf("route %q has negative timeout %d", alias, r.Timeout)
		}
	}

	return nil
}
