# Upgrading

1. Read the [changelog](https://github.com/oculos/fedisport/blob/main/CHANGELOG.md) for
   the release: before 1.0, a minor version may ask for a step.
2. Take a backup.
3. Upgrade:

    ```sh
    git pull
    docker compose up -d --build
    ```

The `migrate` service applies database migrations before the app starts, and
`keycloak-setup` brings Keycloak in line; both run on every `up`. Then clean up old
build layers now and then: `docker builder prune`.

Admins see a banner in **Admin** when a new version is out, and an email if the server
is in [the network](network.md). Security fixes are marked: please don't wait with those.
