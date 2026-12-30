#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# Sourced by the OSWorld workflow and report wrapper. The runner stores only
# the Secrets Manager identifier on disk. Never write the key to GITHUB_ENV.

load_openrouter_key() {
  set +x
  unset OPENROUTER_API_KEY
  local secret_id key
  secret_id=$(cat "$HOME/osworld/openrouter-secret-id") || return 1
  [[ -n $secret_id ]] || return 1
  key=$(aws secretsmanager get-secret-value --region us-east-1 --secret-id "$secret_id" \
    --query SecretString --output text) || return 1
  [[ $key =~ ^sk-or-[A-Za-z0-9_-]+$ ]] || return 1
  if [[ ${GITHUB_ACTIONS:-} == true ]]; then
    printf '::add-mask::%s\n' "$key"
  fi
  export OPENROUTER_API_KEY="$key"
}

configure_osworld_models() {
  # The runner rejects unknown presets before starting any task VMs.
  export OSWORLD_AGENT_MODEL=astra-openrouter
  export OSWORLD_OPENROUTER_AGENT=openai/gpt-6.2-astra
  export OSWORLD_OPENROUTER_VISION_EFFORT=minimal
  unset OSWORLD_OPENROUTER_JUDGE OSWORLD_OPENROUTER_SIMULATOR
  if [[ $BENCHMARK == 2.1 ]]; then
    export OSWORLD_OPENROUTER_JUDGE=openai/gpt-6.2-sol
    export OSWORLD_OPENROUTER_SIMULATOR=openai/gpt-6.1-terra
  fi
}
