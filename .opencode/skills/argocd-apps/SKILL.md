---
name: argocd-apps
description: Use when adding or editing apps under Ansbile/argocd-apps/, working with kustomization.yaml, Application CRs, or ArgoCD Image Updater write-back files.
---

## ArgoCD Apps (`Ansbile/argocd-apps/`)

App changes here do NOT need CI — ArgoCD polls and syncs automatically (self-heal + prune). Exception: the top-level `*-app.yaml` Application CRs are applied by `k3s_apps` (part `image_updater`), so `main.yml` runs for them.

Top-level `media-app.yaml` / `monitoring-app.yaml` / `network-app.yaml` are the Application CRs (Image Updater annotations, `targetRevision: main`). Per-namespace dir (`media/`, `monitoring/`, `network/`):

- `kustomization.yaml` — `resources:` list + `images:` block with `newTag` (the Image Updater write-back target).
- One plain multi-doc YAML per app (Namespace + PV + PVC + Deployment + Service pattern — see `jellyfin.yaml`). Admin UIs behind Authelia (`auth: true` in `nginx_services_local`) get a ClusterIP Service, never a NodePort: a NodePort skips the login.
- To add an app: create its YAML, list it in that dir's `kustomization.yaml`.
- Every PVC carries `argocd.argoproj.io/sync-options: Prune=false,Delete=false` (local-path data goes with a deleted claim; this once wiped Homarr). After a new local-path claim binds, set its PV to `Retain` (`kubectl patch pv <pv> -p '{"spec":{"persistentVolumeReclaimPolicy":"Retain"}}'`) — the StorageClass default is Delete. `homarr-app.yaml` has `prune: false` instead (its chart can't annotate the claim).
- Helm-chart apps get their own Application instead: `homarr-app.yaml` (upstream chart pinned in `targetRevision` with a `# renovate:` comment, values inline in `helm.valuesObject` so the CR is valid when CI applies it from any branch; a values file on `main` would be a ComparisonError on staging and fail the smoke test). Secrets the chart reads from existing Secrets are made by `k3s_apps`.

Excluded from ansible-lint via root `.ansible-lint` (`exclude_paths: [Ansbile/argocd-apps/]`).
