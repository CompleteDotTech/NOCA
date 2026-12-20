<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Screenshot evidence preflight

Enable `evidence = true` in `[jev]` to make `jev_check_evidence` available. It checks one retained screenshot from the current step against one to eight independently visible requirements, each at most 300 characters. Pass the observation ID and optionally the zero-based screenshot artifact index. Without an index the last screenshot is used.

For example, pass `observation_id="obs-1"` and `requirements=["The Save button is visible", "The form shows a confirmation message"]`. The result includes the source observation ID and the selected artifact index, even when you omit the index. Each zero-based requirement index has a `supported`, `missing`, or `uncertain` status. An unavailable decision produces `uncertain` for every item.

These checks are advisory. A `missing` result means the model found no support in this image, which may reflect cropping or ambiguity. The screenshot covers only the visible frame. Cite the original observation as step evidence and use the final assessor to judge completion.
