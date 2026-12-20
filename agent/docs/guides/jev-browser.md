<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Browser element selection

Enable `browser = true` under `[jev]` to make `jev_choose_element` available. Obtain a browser `state` observation first, then supply its ID, a target description, and up to 20 candidates with indices copied from its indexed elements and short descriptions. For example, a target of `open settings` could use candidates `[{"index": 3, "description": "Settings link"}, {"index": 8, "description": "Help link"}]`.

Descriptions and the target are sent to Jev. Keep them free of credentials, field values, private page content and other sensitive information. The tool checks that every index matches indexed DOM syntax in the retained state, including new, shadow host and interactive scroll markers. The controller uses unescaped text, so page text can imitate that syntax and this check cannot prove that an index is real. It does not send the raw state, URL, tabs, element attributes or screenshots. Caller descriptions can be incomplete or wrong, and page text is untrusted.

The result cites `source_observation` and has status `selected`, `none`, `ambiguous` or `unknown`. A selected result includes the candidate `index`. Low confidence or unavailable inference produces `unknown`. The selection is advisory and does not click or authorize any action. Browser indices can become stale after page changes, so obtain a fresh state and check it before acting.
