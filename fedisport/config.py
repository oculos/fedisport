"""Runtime configuration. Everything comes from the environment (12-factor)."""

from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FEDISPORT_", env_file=".env", extra="ignore")

    # Public identity of this instance: actors live at https://{domain}/users/{name}
    domain: str = "localhost"
    public_url: str = "http://localhost:8000"  # where browsers reach this instance
    # the server's name until an admin sets one (Admin → Site), and for Keycloak's realm
    name: str = "Fedisport"
    # the bundled Keycloak's public address (https://auth.example): the OIDC issuer and
    # discovery URL below follow from it when they're left empty
    keycloak_public_url: str = Field("", validation_alias="KEYCLOAK_PUBLIC_URL")

    database_url: str = "postgresql+psycopg://fedisport:fedisport@db:5432/fedisport"

    # Fernet key (urlsafe base64, 32 bytes) used to encrypt ActivityPub private keys at rest.
    # Generate with: fedisport gen-secret
    key_encryption_key: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")

    # Any standards-compliant OpenID Connect provider.
    oidc_issuer: str = ""  # must equal the `iss` in tokens (the provider's public URL)
    # Optional: where *this server* fetches discovery from, when that differs from the
    # public issuer (e.g. Keycloak in the same compose network). Empty = derive from issuer.
    oidc_discovery_url: str = ""
    oidc_client_id: str = "fedisport"
    oidc_client_secret: SecretStr = SecretStr("")
    # "none" or "keycloak": optional admin conveniences (invite emails, IdP-side deletion)
    idp_admin: str = "none"
    # with idp_admin=keycloak: a separate confidential client whose service account may
    # only manage users (see README); reached inside the compose network
    idp_admin_url: str = "http://keycloak:8080"
    idp_admin_realm: str = "fedisport"
    idp_admin_client_id: str = "fedisport-admin"
    idp_admin_client_secret: SecretStr = SecretStr("")

    upload_dir: str = "/data/uploads"
    max_upload_bytes: int = 50 * 1024 * 1024
    # town-level place names: "none" (default) or "nominatim" (see domain/geocode.py)
    geocoder: str = "none"
    geocoder_url: str = "https://nominatim.openstreetmap.org"
    geocoder_language: str = "en"  # place names in this language ("Oslo, Norway")
    # Basemaps under routes (OpenStreetMap vector tiles, self-hosted; see domain/maps.py):
    #   "off"      no basemap, routes are drawn as sketches
    #   "regions"  cut only the areas activities are in out of the remote planet, on demand
    #   "planet"   serve a whole-planet file you downloaded yourself (map_planet_path)
    maps: str = "off"
    map_dir: str = "/data/tiles"
    map_build_url: str = ""  # empty: the latest Protomaps daily build
    map_planet_path: str = ""
    map_max_gb: float = 5.0  # disk budget for regions
    map_maxzoom: int = 14  # street level; the browser overzooms beyond this
    # the landing page's "See an example": an activity id shown to anyone, trimmed route
    # and no heart rate, whatever its visibility. Unset: a synthetic run.
    example_activity: int | None = None
    pmtiles_bin: str = "pmtiles"
    # processes for parsing and photo work: -1 = one per core minus one, 0 = inline
    cpu_workers: int = -1
    # Strava archives include photos and can be large; only activities are read from them
    max_import_bytes: int = 4 * 1024 * 1024 * 1024

    @model_validator(mode="after")
    def _derived(self) -> "Settings":
        """With the bundled Keycloak, its public address is enough: the issuer is its
        realm there, and discovery goes straight to the container."""
        kc = self.keycloak_public_url.rstrip("/")
        if kc and not self.oidc_issuer:
            self.oidc_issuer = f"{kc}/realms/{self.idp_admin_realm}"
        if kc and not self.oidc_discovery_url and self.idp_admin == "keycloak":
            self.oidc_discovery_url = (
                f"{self.idp_admin_url.rstrip('/')}/realms/{self.idp_admin_realm}"
                "/.well-known/openid-configuration"
            )
        return self

    # what other servers may send: deliveries per client address (a minute's worth may
    # come at once), and fetches of keys we don't know yet, per server
    # the Join page's proof-of-work: the largest number a browser may have to try
    # (domain/pow.py). 150 000 takes a few seconds on a phone; doubled while it's busy
    signup_pow: int = 150_000
    # the Fedisport network (domain/network.py): where the daily update check and the
    # opt-in registry live; FEDISPORT_UPDATE_CHECK=false stops the check
    hub_url: str = "https://api.joinfedisport.org"
    update_check: bool = True
    # where people can get this server's source code (AGPL-3.0, section 13). If you run
    # a changed Fedisport, point this at where your changes are published.
    source_url: str = "https://github.com/oculos/fedisport"
    inbox_per_minute: int = 300
    key_fetches_per_minute: int = 30


@lru_cache
def get_settings() -> Settings:
    return Settings()
