<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Jev alert detection

Follow the [Jev setup guide](jev.md) and enable `allow_images: true` on the host router. Each assessment sends the selected screenshot and any expected state to TypeSafe.

Enable `alerts = true` in the `[jev]` settings to make `jev_detect_alerts` available. It assesses a retained screenshot for visible errors and dialogs. An optional expected state also checks for visible contradictions.

Use a computer or browser observation from the current step that contains a retained screenshot. For example, call `jev_detect_alerts` with `observation_id="obs-1"` and `expected_state="The settings page is open"`. Supply `artifact_index=0` to select the first screenshot in an observation. Without an index the tool uses the last screenshot and reports its index.

At the default threshold of 0.9, a probability of at least 0.9 gives `detected` and a probability of at most 0.1 gives `not_detected`. Intermediate probabilities and unavailable assessments give `uncertain`. The unexpected state is `not_checked` when no expected state is supplied.

Results cite the source observation and are advisory. A screenshot can be stale, incomplete, or visually ambiguous, and a missing alert does not establish that an operation succeeded. The tool does not dismiss dialogs, approve requests, or take actions. Inspect fresh evidence before deciding what to do next.
