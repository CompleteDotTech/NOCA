# NOCA CLI operator handbook

The handbook uses Fern 5.168.0. Pages are MDX in `docs/`, navigation is in `docs/index.yml`, media is in `assets/`, and hosting/theme settings are in `fern/`. The CLI guide is the first entry under Using NOCA; the generated command catalogue is under Reference.

## Requirements

- Node.js 22 or newer, with npm.
- pnpm on your PATH to prepare the preview runtime.
- Internet access for dependency installation and the first runtime download.
- Git LFS to hydrate the overview video.

Install pnpm if needed:

```bash
npm install -g pnpm@10.11.0
```

## Demo media

After installing Git LFS, hydrate the demo from the repository root:

```bash
git lfs install --local
git lfs pull --include="hosted_docs/assets/videos/noca.mp4"
```

## Local preview

From the repository root:

```bash
cd hosted_docs
npm ci
npm start
```

Open `http://localhost:3000/noca`. Stop the preview with Ctrl+C. If the article refreshes but navigation stays cached after editing `docs/index.yml`, restart the preview.

The configuration selects the shared NVIDIA theme. Use `npx fern login` with an authorized NVIDIA account or provide `FERN_TOKEN` from your credential environment to load it. Without access, the preview uses the configured local NVIDIA-color fallback. Published redirect-history checks also need authentication.

## Validation

From `hosted_docs`:

```bash
npm run audit:ci
npm run build
```

`build` validates Fern configuration, MDX, and strict internal links. It does not publish the site or create a static build directory. CI runs a clean locked install, the zero-advisory audit gate, and the same validation.

The lockfile contains the same 11 Fern-related package entries as the migration branch. The separately downloaded preview runtime is outside that inventory. See `THIRD_PARTY_NOTICES.md` and `third_party/licenses/npm/FERN_NOTICES.md` at the repository root for dependency and license scope, including the unresolved BAML wrapper license metadata.

## Fern automation

- `check-docs.yml` validates PRs, default-branch pushes, manual runs, and reusable calls from the publisher. Authentication enables the published redirect-history check.
- `preview-docs.yml` publishes a preview and updates its URL comment for documentation PRs from this repository. Fork PRs are skipped.
- `staging-docs.yml` publishes a staging preview for default-branch documentation changes or a manual run on that branch.
- `publish-docs.yml` validates before publication on release/docs-only tags or an eligible manual run. Production runs use the `production` GitHub environment.

The preview and staging workflows run only in `NVIDIA/NOCA`; copies of the repository skip them. Publishing requires the NVIDIA organization's `FERN_TOKEN`. Configure production environment reviewers and branch/tag rules before using it. Local build and preview commands do not run these publishing workflows. The configured production destination still requires the hosting owner's access/domain review.

## Command-reference maintenance

Build the intended CLI revision from the repository root. From `hosted_docs`, run:

```bash
python3 scripts/render_cli_reference.py --binary /absolute/path/to/noca
python3 scripts/render_cli_reference.py --binary /absolute/path/to/noca --check
```

Go CI checks the reference against its compiled CLI. Home-relative defaults render as `~` for reproducibility; the raw capture retains actual output. Keep semantic notes in the renderer; verify runtime behavior against command handlers as well as generated help.

## Controller API reference maintenance

Use a Python environment with the dependencies in `controllers/computer_controller/requirements-test.txt`. From the repository root:

```bash
python hosted_docs/scripts/generate_controller_reference.py
python hosted_docs/scripts/generate_controller_reference.py --check
```

The generator reads local route signatures and request/response models without starting services or contacting targets. Browser and terminal response definitions also describe handler-returned data; update these definitions when handler behavior changes. Computer request schemas restrict action variants to those supported by execution. Runtime capabilities still determine which native operations are available. Each endpoint has a custom cURL example with an explicit CA path; its synthetic request fields are validated against the generated schema.

Generated OpenAPI documents live in `hosted_docs/apis/`; matching copyable JSON panels live in `hosted_docs/snippets/controller-schemas/`. The three workspaces in `hosted_docs/fern/apis/` feed the **Reference → Controller APIs** navigation. Run the documentation build after regeneration to validate the Fern configuration and links.
