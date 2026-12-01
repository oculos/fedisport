# Changelog

All notable changes. Versions follow [semantic versioning](https://semver.org/); before
1.0, a minor version may need steps on upgrade, and its notes say so.

## 0.1.2 (2026-12-01)

- **Network:** after an upgrade, a listed server tells joinfedisport.org within about
  10 minutes, so the server list shows the new version the same day.

## 0.1.1 (2026-12-01)

- **Domain blocks:** suggestions from followed lists can be ticked and blocked or
  dismissed together, with quick picks for suspends and limits; switching a list to
  "Apply at once" also applies what it has waiting.
- **Network:** saving Admin → Site tells joinfedisport.org right away, so a change of
  name, description or sign-up mode shows in the server list without waiting a day.
- **Logs:** every activity the inbox drops unread is now logged with its type and
  sender: deletions of accounts this server never knew (Mastodon tells every server it
  knows), and anything from a suspended server.

No steps needed on upgrade.

## 0.1.0 (2026-11-30)

The first release.

**Activities.** Uploads (.fit, .gpx, .tcx), manual entries, and imports from Strava
archives, Garmin Connect (personal API key, with review before saving) and other
Fedisport servers. Activity pages with maps, pace colours, kilometre markers, splits,
laps, charts, personal bests, photos and gear.

**Privacy.** Hidden places and trimmed starts and ends; who sees each activity
(everyone, followers, only you); who sees maps (everyone, this server, only you);
heart rate only with explicit consent, never federated; profile modes (open,
approving followers, private); a full export and account deletion that other servers
are told about.

**Fediverse.** Activities federate as ActivityPub notes with a map picture (Mastodon and
others) and the route itself for other Fedisport servers; follows, likes, comments and
replies both ways; account moves (`Move`, aliases) and import of an export from another
server.

**Safety.** Reports from people here and from other servers (`Flag`), an admin queue,
suspending accounts here and elsewhere; per-person blocks and mutes; domain blocks with
Mastodon-compatible CSV import and export and subscriptions to other servers' lists;
inbox rate limits; HTTP-signature checks; a security review.

**Running an instance.** Docker compose with Postgres/PostGIS, Keycloak (passkeys,
two-factor, email) set up by `fedisport setup-keycloak`; `fedisport new-env` for a new
instance; your logo and name on every page and on the sign-in pages; terms and privacy
notice with versioned consent; sign-ups by invite, approval or open, with a self-hosted
proof-of-work check; encrypted, tested backups with restic.
