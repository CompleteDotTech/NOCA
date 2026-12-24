<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Jev waiting

Enable `waiting = true` under `[jev]` to offer short read-only waits. The tools are advisory and do not perform actions or certify task completion.

`jev_wait_until` accepts a screenshot observation ID and a specific visual condition such as "The loading spinner is gone". Cite a screenshot from `computer` or a previous visual wait in the same step. The wait uses the controller’s capture scope even if the optional parser failed.

The tool captures the same root or display, asks Jev about changed images and skips repeated inference for identical image bytes. If the capture scope is missing or changes, the wait ends with `unavailable`. Capture a new computer screenshot after an action if its successor lacks the scope metadata. Inspect the final screenshot returned as the tool observation before deciding what to do next. The result `unknown` means the condition could not be assessed confidently. `not_observed` means it was not confidently visible in the sampled captures.

`jev_wait_download` accepts an observed download ID and its browser observation ID. The source must be a download click acknowledgement or a download list, status or progress record from the same browser session. It requires the normal browser approval and uses structured status without a Jev request. A status bound to the requested download includes its `download_id`. A `completed` status is a browser report and a reported path still needs appropriate verification.

Prefer the controller ID returned by a download click. The browser watchdog can drop an active ID when a transfer ends, and the completed file can appear under a different ID. If a status lookup returns 404, the wait returns `unavailable`. Check the session and get a fresh `downloads` observation. Verify the intended download before relying on completion. A matching filename alone cannot establish that two IDs refer to the same transfer.

Each wait takes one to five samples, separated by one to five seconds. Requests and inference can add time. Unknown responses and service failures stop the wait. Cancellation interrupts it. These short waits do not guarantee detection of transient states or completion of long downloads.
