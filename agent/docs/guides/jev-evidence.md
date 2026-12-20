<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Screenshot evidence preflight

Follow the [Jev setup](jev.md) and enable image forwarding on the host router. Set `evidence = true` in `[jev]` to make `jev_check_evidence` available in computer and browser steps.

The tool checks one retained screenshot from the current step against one to eight independently visible requirements, each at most 300 characters. Pass the observation ID and optionally the zero-based screenshot artifact index. Without an index the last screenshot is used.

For example, pass `observation_id="obs-1"` and `requirements=["The Save button is visible", "The form shows a confirmation message"]`. The result includes the source observation ID and the selected artifact index, even when you omit the index. Each requirement has a zero-based index and a status.

With the default threshold of 0.9, a score of 0.9 or higher means `supported` and a score of 0.1 or lower means `missing`. Scores in between mean `uncertain`. An unavailable decision produces `uncertain` for every item.

These checks are advisory. A `missing` result means the model found no support in this image, which may reflect cropping or ambiguity. The screenshot covers only the visible frame. Cite the original observation as step evidence and use the final assessor to judge completion.

The final assessor selects only the last image from each observation it includes. If a requirement depends on an earlier image in a batch, capture that state as a separate observation when possible.
