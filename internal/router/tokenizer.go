// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package router

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"unicode/utf8"
)

// TokenizerConfig pins an operator-supplied .tiktoken mergeable-rank table.
// No provider or user-supplied tokenizer service sees unchecked prompts.
type TokenizerConfig struct {
	File   string `yaml:"file"`
	SHA256 string `yaml:"sha256"`
}

type tokenVocabulary struct {
	ranks map[uint32]string
}

const maxVocabularyBytes = 16 << 20

var (
	errTokenPrompt = errors.New("token prompts require known integer IDs forming valid UTF-8 text")
	errTokenConfig = errors.New("configured token vocabulary unavailable or invalid")
)

// Resolve by provider and actual model, never by a request-supplied encoding.
// Publish the table with the route. Broken tables affect only token prompts.
func prepareTokenizers(cfg Config) Config {
	cfg.Routes = maps.Clone(cfg.Routes)
	loaded := make(map[TokenizerConfig]*tokenVocabulary)
	for alias, route := range cfg.Routes {
		route.vocabulary = nil
		spec, ok := cfg.Tokenizers[route.Provider][route.Model]
		if cfg.Guardrails.Enabled && ok && routeCapability(route) == CapabilityChat {
			if loaded[spec] == nil {
				loaded[spec] = &tokenVocabulary{ranks: readRanks(spec)}
			}
			route.vocabulary = loaded[spec]
		}
		cfg.Routes[alias] = route
	}
	return cfg
}

func readRanks(spec TokenizerConfig) map[uint32]string {
	digest, err := hex.DecodeString(spec.SHA256)
	if err != nil || len(digest) != sha256.Size || !filepath.IsAbs(spec.File) {
		return nil
	}
	info, err := os.Stat(spec.File)
	if err != nil || !info.Mode().IsRegular() || info.Size() > maxVocabularyBytes {
		return nil
	}
	f, err := os.Open(spec.File)
	if err != nil {
		return nil
	}
	defer func() { _ = f.Close() }()
	data, err := io.ReadAll(io.LimitReader(f, maxVocabularyBytes+1))
	if err != nil || len(data) > maxVocabularyBytes {
		return nil
	}
	sum := sha256.Sum256(data)
	if !bytes.Equal(sum[:], digest) {
		return nil
	}
	return parseRanks(data)
}

func parseRanks(data []byte) map[uint32]string {
	ranks := make(map[uint32]string)
	seen := make(map[string]bool)
	s := bufio.NewScanner(bytes.NewReader(data))
	for s.Scan() {
		fields := strings.Fields(s.Text())
		if len(fields) != 2 {
			return nil
		}
		id, err := strconv.ParseUint(fields[1], 10, 32)
		if err != nil || ranks[uint32(id)] != "" {
			return nil
		}
		piece, err := base64.StdEncoding.Strict().DecodeString(fields[0])
		if err != nil || len(piece) == 0 || seen[string(piece)] {
			return nil
		}
		ranks[uint32(id)] = string(piece)
		seen[string(piece)] = true
	}
	if s.Err() != nil || len(ranks) == 0 {
		return nil
	}
	return ranks
}

// Decode only numeric prompt shapes. The existing text path still validates
// mixed inputs, messages and suffixes. Forward the very same decoded text to
// prevent a different upstream tokenizer from interpreting unchecked IDs.
func normalizeTokenPrompt(payload map[string]any, v *tokenVocabulary) (bool, error) {
	ids, _ := payload["prompt"].([]any)
	if len(ids) == 0 {
		return false, nil
	}
	switch ids[0].(type) {
	case json.Number, []any:
	default:
		return false, nil
	}
	if v == nil {
		return false, errors.New("no trusted vocabulary for this model; send a text prompt")
	}
	if v.ranks == nil {
		return false, errTokenConfig
	}
	text, err := v.decode(ids, maxRequestBody)
	if err != nil {
		return false, err
	}
	payload["prompt"] = text
	return true, nil
}

func (v *tokenVocabulary) decode(ids []any, remaining int) (any, error) {
	if _, batch := ids[0].([]any); !batch {
		return v.sequence(ids, remaining)
	}
	prompts := make([]any, 0, len(ids))
	for _, raw := range ids {
		seq, ok := raw.([]any)
		if !ok {
			return nil, errTokenPrompt
		}
		text, err := v.sequence(seq, remaining)
		if err != nil {
			return nil, err
		}
		remaining -= len(text)
		prompts = append(prompts, text)
	}
	return prompts, nil
}

func (v *tokenVocabulary) sequence(ids []any, remaining int) (string, error) {
	var out strings.Builder
	for _, raw := range ids {
		n, ok := raw.(json.Number)
		if !ok {
			return "", errTokenPrompt
		}
		id, err := strconv.ParseUint(n.String(), 10, 32)
		piece := v.ranks[uint32(id)]
		if err != nil || piece == "" || len(piece) > remaining-out.Len() {
			return "", errTokenPrompt
		}
		out.WriteString(piece)
	}
	// A UTF-8 character may span tokens, but cannot span two batch entries.
	if out.Len() == 0 || !utf8.ValidString(out.String()) {
		return "", errTokenPrompt
	}
	return out.String(), nil
}
