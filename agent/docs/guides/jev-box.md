<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Experimental element location

Enable `box = true` in `[jev]` to make `jev_locate_element` available. Give it the observation ID of an original computer screenshot and a short description of the desired visible element, such as `Save button in the toolbar`.

The tool asks Jev whether the target is present and unique, and requests its bounding box in one batch. When confidence is sufficient, it returns advisory `capture_px` edges in the original screenshot coordinate system, with the source observation and its state ID. The edges may be fractional. The right and bottom edges can reach the screenshot width and height. An uncertain or unavailable answer returns `unknown`. Both results include `source_observation` and `source_artifact_index`. The index is always zero because the tool accepts only observations with one screenshot.

The screenshot state can become stale. Check the target and use the normal state freshness rules before acting, including refreshing after actions or stale-state errors. This tool never clicks. It cannot locate elements in zooms, browser images, or action result screenshots. Ambiguous or occluded elements may be missed. The agent resizes images without cropping, and unsupported image aspect ratios can lead to an unknown result.
