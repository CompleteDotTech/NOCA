<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Screenshot evidence preflight

Enable `evidence = true` in `[jev]` to make `jev_check_evidence` available. It checks one retained screenshot against one to eight independently visible requirements, each at most 300 characters. Pass the observation ID and optionally the screenshot artifact index. Without an index the last screenshot is used.

For example, pass `observation_id="obs-1"` and `requirements=["The Save button is visible", "The form shows a confirmation message"]`. The result identifies the source observation and artifact and gives each zero-based requirement index a `supported`, `missing`, or `uncertain` status. A provider failure produces `uncertain` for every item.

These checks are advisory. A `missing` result means the model found no support in this image, which may reflect cropping or ambiguity. A screenshot cannot establish hidden state or actions outside the visible frame. Use the normal final assessor and the full evidence available to it to judge completion.
