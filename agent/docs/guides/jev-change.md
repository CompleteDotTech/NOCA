<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Comparing retained screens

Enable `change = true` in the `[jev]` configuration table to make
`jev_screen_change` available. It compares two original retained screenshot
observations. Optional artifact indices select an image from each observation.
The default is the last image in that observation. The result includes the
indices of the screenshots used.

For example, compare `before_observation_id="obs-1"` with
`after_observation_id="obs-2"`. Add `condition="The Save button became enabled"`
to ask whether that particular visible change occurred. Keep the condition
specific and at most 500 characters.

The tool compares decoded pixels locally using each image's display orientation.
When the pixels differ, Jev assesses whether a change is meaningful or cosmetic
and, if requested, whether the specific change occurred. The result can be
uncertain, including when Jev is unavailable. These are advisory assessments of
retained images. They do not establish the current screen state, authorize an
action, or prove task completion.
