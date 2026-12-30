// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package sandboxcfg

import (
	"bytes"
	"context"
	"fmt"
	"sort"
	"strings"

	"github.com/NVIDIA/NOCA/internal/inferenceendpoint"
	"github.com/pelletier/go-toml/v2"
	"github.com/pelletier/go-toml/v2/unstable"
)

// RewriteModelProfiles resolves only managed router-backed models. Direct endpoints and
// all user model parameters retain their values. A repeated sync is a no-op.
func RewriteModelProfiles(data []byte, profiles map[string]string) ([]byte, error) {
	var config map[string]any
	if err := toml.Unmarshal(data, &config); err != nil {
		return nil, fmt.Errorf("invalid agent TOML configuration")
	}
	models, _ := config["models"].(map[string]any)
	changes := make(map[string]profileChange)
	for name, entry := range models {
		model, ok := entry.(map[string]any)
		if !ok {
			continue
		}
		base, _ := model["base_url"].(string)
		if strings.TrimSuffix(base, "/") != inferenceendpoint.BaseURL {
			continue
		}
		alias, _ := model["model"].(string)
		profile, ok := profiles[alias]
		if !ok {
			return nil, fmt.Errorf("no router backend profile for model alias %q", alias)
		}
		if err := validateProfileAPI(model, alias, profile); err != nil {
			return nil, err
		}

		if model["profile_model"] != profile {
			_, exists := model["profile_model"]
			changes[name] = profileChange{value: profile, exists: exists}
		}
	}
	if len(changes) == 0 {
		return data, nil
	}
	return editProfileFields(data, changes)
}

func validateProfileAPI(model map[string]any, alias, profile string) error {
	// The API selects the agent-to-router protocol, not the upstream API.
	// Preserve the user's choice; the Anthropic adapter only accepts Chat.
	api := "chat"
	if value, exists := model["api"]; exists {
		var valid bool
		api, valid = value.(string)
		if !valid || (api != "chat" && api != "responses") {
			return fmt.Errorf("model alias %q: api must be chat or responses", alias)
		}
	}
	if api == "responses" && strings.HasPrefix(profile, "anthropic:") {
		return fmt.Errorf("model alias %q: Anthropic routes do not support api=responses; use api=chat", alias)
	}
	return nil
}

// Use parser source ranges so comments, quoting, ordering and unrelated bytes
// survive synchronization, including dotted keys and inline model tables.
type profileChange struct {
	value  string
	exists bool
}

type profileEdit struct {
	start, end int
	text       string
}

type profileEditor struct {
	data    []byte
	changes map[string]profileChange
	edits   []profileEdit
	newline string
}

func profileNodeKeys(node *unstable.Node) (names []string, first, last *unstable.Node) {
	keys := node.Key()
	for keys.Next() {
		last = keys.Node()
		if first == nil {
			first = last
		}
		names = append(names, string(last.Data))
	}
	return
}

func (e *profileEditor) visit(node *unstable.Node, parent []string, inline bool) error {
	names, first, last := profileNodeKeys(node)
	path := append(append([]string(nil), parent...), names...)
	value := node.Value()
	if len(path) == 3 && path[0] == "models" {
		if err := e.editValue(path, value, first, last, inline); err != nil {
			return err
		}
	}
	if value.Kind != unstable.InlineTable {
		return nil
	}
	children := value.Children()
	for children.Next() {
		if err := e.visit(children.Node(), path, true); err != nil {
			return err
		}
	}
	return nil
}

func (e *profileEditor) editValue(path []string, value, first, last *unstable.Node, inline bool) error {
	change, pending := e.changes[path[1]]
	if !pending || (change.exists && path[2] != "profile_model") {
		return nil
	}
	encoded, err := toml.Marshal(map[string]string{"profile_model": change.value})
	if err != nil {
		return err
	}
	field := strings.TrimSuffix(string(encoded), "\n")
	if change.exists {
		if value.Kind != unstable.String {
			return fmt.Errorf("profile_model must be a string")
		}
		start := int(value.Raw.Offset)
		e.edits = append(e.edits, profileEdit{start, start + int(value.Raw.Length), strings.TrimPrefix(field, "profile_model = ")})
	} else {
		start := int(first.Raw.Offset)
		prefix := string(e.data[start:int(last.Raw.Offset)])
		separator := ", "
		if !inline {
			lineStart := bytes.LastIndexByte(e.data[:start], '\n') + 1
			separator = e.newline + string(e.data[lineStart:start])
		}
		e.edits = append(e.edits, profileEdit{start, start, prefix + field + separator})
	}
	delete(e.changes, path[1])
	return nil
}

func editProfileFields(data []byte, changes map[string]profileChange) ([]byte, error) {
	editor := profileEditor{data: data, changes: changes, newline: "\n"}
	if bytes.Contains(data, []byte("\r\n")) {
		editor.newline = "\r\n"
	}
	var parser unstable.Parser
	parser.Reset(data)
	var section []string
	for parser.NextExpression() {
		node := parser.Expression()
		switch node.Kind {
		case unstable.Table, unstable.ArrayTable:
			section, _, _ = profileNodeKeys(node)
		case unstable.KeyValue:
			if err := editor.visit(node, section, false); err != nil {
				return nil, err
			}
		}
	}
	if parser.Error() != nil || len(changes) != 0 {
		return nil, fmt.Errorf("cannot locate agent model profile fields")
	}
	sort.Slice(editor.edits, func(i, j int) bool { return editor.edits[i].start > editor.edits[j].start })
	result := append([]byte(nil), data...)
	for _, e := range editor.edits {
		result = append(append(append([]byte(nil), result[:e.start]...), e.text...), result[e.end:]...)
	}
	return result, nil
}

func SyncModelProfiles(ctx context.Context, runtime CommandRunner, target string, profiles map[string]string) error {
	return updateModelConfig(ctx, runtime, target, func(data []byte) ([]byte, error) {
		return RewriteModelProfiles(data, profiles)
	})
}

func updateModelConfig(ctx context.Context, runtime CommandRunner, target string, rewrite func([]byte) ([]byte, error)) error {
	result, err := runtime.Run(ctx, "sandbox", "exec", "-n", target, "--no-tty", "--timeout", "10", "--", "cat", ConfigPath)
	if err != nil {
		return fmt.Errorf("read agent model profiles: %w", err)
	}
	data := []byte(result.Stdout)
	updated, err := rewrite(data)
	if err != nil {
		return err
	}
	if string(updated) == string(data) {
		return nil
	}
	if err := replaceSandboxConfig(ctx, runtime, target, ConfigPath, data, updated); err != nil {
		return fmt.Errorf("sync agent model profiles: %w", err)
	}
	return nil
}
