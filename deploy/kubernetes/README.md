# Fedisport on Kubernetes

`deploy/` is a [kustomize](https://kustomize.io) base: everything a Fedisport server
needs, with nothing about your cluster in it. You write an **overlay** (your domain,
settings, storage, ingress) that points at a release of the base, and apply that.
`examples/kubernetes/` (at the top of the repository) is a complete overlay to copy.

| | |
|---|---|
| `db` | Postgres 16 + PostGIS (StatefulSet), databases `fedisport` and `keycloak` |
| `keycloak` | sign-in, with Fedisport's theme and your logo |
| `web` | the site; runs the migrations in its init container |
| `worker` | background jobs (`replicas` and `--concurrency` for heavy imports) |
| `keycloak-setup` | CronJob: the realm, clients and email from your settings, hourly |
| `components/backup` | optional: nightly restic backups and a monthly restore drill |

## A new server

```sh
cp -r examples/kubernetes ~/my-fedisport && cd ~/my-fedisport
docker run --rm ghcr.io/oculos/fedisport:0.1.0 fedisport new-env --domain run.example --name "Run Club" > .env
#   edit .env: the email settings (KEYCLOAK_SMTP_*), maps, place names
sh make-secrets.sh .env fedisport      # Secret in the cluster, settings.env here
rm .env                                # (after copying FEDISPORT_KEY_ENCRYPTION_KEY to a safe place)
```

Then edit the overlay:

- `kustomization.yaml`: the base as `github.com/oculos/fedisport//deploy?ref=v0.1.0`, the
  image tag, your storage class (a patch), the backup component if you want it;
- `ingress.yaml`: your two hosts (`run.example`, `auth.run.example`), your ingress class
  and TLS;
- `networkpolicy.yaml`: your ingress controller's namespace.

```sh
kubectl apply -k .
kubectl -n fedisport get pods -w                   # db, keycloak (1–2 min), web, worker
kubectl -n fedisport create job --from=cronjob/keycloak-setup ks-now   # the realm, now
kubectl -n fedisport exec deploy/web -- fedisport invite --note me     # the first admin
```

## Things to know

- **Storage:** `uploads` is mounted by web, worker and Keycloak (the logo), and `tiles` by
  web and worker: use a ReadWriteMany class (NFS, CephFS, Longhorn RWX…) if those pods
  can land on different nodes. Keep headroom on `db`: Postgres spills big sorts there.
- **The key-encryption key** in the Secret decrypts every stored file and key. Keep a copy
  outside the cluster; `make-secrets.sh` refuses to replace an existing Secret.
- **Keycloak's admin console** stays off the public host:
  `kubectl -n fedisport port-forward svc/keycloak 8080:8080`, then
  http://localhost:8080/admin/ (user `admin`, `KEYCLOAK_ADMIN_PASSWORD` from the Secret).
- **Behind a proxy that does TLS in front of the ingress,** pass `X-Forwarded-Proto:
  https` and `X-Forwarded-Port: 443`, or Keycloak rejects the browser's Origin.
- **One web replica** is plenty for a small server; the inbox rate limits count per pod.
- **Upgrading:** change the image tag (and the base's `ref`) and apply; web migrates
  before serving. Then run `keycloak-setup` once.

## Backups

```sh
RESTIC_REPOSITORY=s3:https://s3.example/my-bucket S3_ACCESS_KEY=… S3_SECRET_KEY=… \
  sh make-backup-secret.sh fedisport
```

Add the component to the overlay, apply, and run one now:
`kubectl -n fedisport create job --from=cronjob/backup backup-now`. Save the repository
password (the script prints how). Restic names the host `BACKUP_HOST` (in
`settings.env`) or the domain.
