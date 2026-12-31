# external-dns PR dry-run

`.github/workflows/external-dns-dry-run.yml` runs `external-dns --dry-run --once`
on pull requests that touch the external-dns configuration, and posts a single
updated PR comment listing every planned DNS record operation (CREATE / UPDATE /
DELETE). Nothing is written to Cloudflare or to Kubernetes `DNSRecord` objects.

## How it works

1. `helm pull` fetches the chart version pinned by the PR's
   `external-dns-cedille.argoapp.yaml` (vendored `charts/` are gitignored), then
   `helm template` renders it with **the PR's**
   `common/external-dns-cedille/values.yaml` and `txtOwnerId=k8s-shared-cedille`.
   That way the dry-run uses the proposed `policy` (e.g. `sync`) rather than the
   currently deployed one.
2. `scripts/external-dns-pr-dry-run.py render` extracts the image and args from
   the rendered Deployment and appends `--dry-run --once`.
3. The same `registry.k8s.io/external-dns/external-dns:v0.24.0` image runs in a
   container with a read-only kubeconfig and `CF_API_TOKEN`.
4. `scripts/external-dns-pr-dry-run.py comment` parses the logrus
   `Changing record.` lines into a Markdown table and the workflow creates (or
   updates, via the `<!-- external-dns-dry-run -->` marker) a PR comment.

## Required GitHub Actions secrets (repo `ClubCedille/k8s-base`)

| Secret | Purpose |
|---|---|
| `K8S_SHARED_DRYRUN_KUBECONFIG` | Static read-only kubeconfig for `k8s-shared` |
| `CLOUDFLARE_DRYRUN_TOKEN` | Cloudflare API token with `Zone:DNS:Read` on `cedille.club` |

The read-only Kubernetes identity is `common/external-dns-cedille/dryrun-rbac/rbac.yaml`
(bound to `ServiceAccount`/`User`/`Group` `external-dns-dryrun`). To generate a
long-lived kubeconfig for the GitHub secret (requires an authenticated `omnictl`):

```bash
omnictl kubeconfig --context cedille-shared -c k8s-shared \
  --service-account=true --user=external-dns-dryrun \
  --groups=external-dns-dryrun --ttl=8760h \
  /tmp/external-dns-dryrun-kubeconfig --force
gh secret set K8S_SHARED_DRYRUN_KUBECONFIG --repo ClubCedille/k8s-base \
  < /tmp/external-dns-dryrun-kubeconfig
```

`CLOUDFLARE_DRYRUN_TOKEN` is initially seeded with the existing
`cloudflare-token-cedille` value; replace it with a dedicated read-only token
scoped to `Zone:DNS:Read` on `cedille.club`.

> Bootstrap note: `K8S_SHARED_DRYRUN_KUBECONFIG` is initially set to a
> short-lived (12h) OIDC kubeconfig so the workflow can be validated
> immediately; rotate it to the Omni service-account kubeconfig above before
> that token expires.

Fork PRs are skipped because repository secrets are not available to them.
