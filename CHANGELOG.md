# Changelog

All notable changes. Versions follow [semantic versioning](https://semver.org/); before
1.0, a minor version may need steps on upgrade, and its notes say so.

## 0.1.19 (2027-01-01)

- **Profile changes reach other servers.** A new picture, name or bio, a change of who
  may follow, or an added or removed old account is sent to the servers of your
  followers as an Update. Until now they only noticed when they looked the profile up
  again, which Pixelfed does only after three months.
- **See everyone who liked an activity.** When the names don't all fit ("… and 3
  others liked this"), the line opens a list of everyone, with links to their profiles.
- Upgrading: nothing to do.

## 0.1.18 (2027-01-01)

- **Keycloak 26.8.4** in the bundled setups (Compose and Kubernetes), up from 26.4, for
  its security fixes.
- **`fedisport setup-keycloak` gives the account-management client the new
  `kc-admin-api` scope.** From Keycloak 26.8 the admin API refuses tokens without it,
  so deleting an account from Fedisport would fail. The hourly `keycloak-setup` job
  (Kubernetes) and `keycloak-setup` on every `up` (Compose) do it by themselves;
  older Keycloaks have no such scope and are left alone.
- **Fix: coming back from the sign-in page with an error** (cancelled, or an old
  link) showed a server error; it now says what happened, and a cancelled change of
  password or two-step setup goes back to Settings.
- Upgrading: Keycloak updates its own database on first start (a minute or two, with
  sign-in unavailable meanwhile), and there's no way back to 26.4 without a backup:
  take one of the `keycloak` database first. Then run `setup-keycloak` once (or wait
  for the hourly job). If you run your own Keycloak 26.8 with `FEDISPORT_IDP_ADMIN=keycloak`,
  add `kc-admin-api` to the admin client's default scopes.

## 0.1.17 (2027-01-01)

- **Pull to refresh in the Home Screen app.** Safari's own gesture goes away once
  Fedisport is added to the Home Screen; pulling down at the top of a page reloads it
  again. It asks first when a form has changes that a reload would lose.
- **Adding photos while editing an activity keeps your other edits.** Uploading,
  describing or removing a photo now updates only the Photos card, instead of loading
  the page again and losing a changed title or notes. It says so when an upload fails.
- **Fix: pages and photos sometimes failed with an error** for people with a personal
  Garmin key connected: when several requests came at once, one of them crashed on a
  background check that was already queued.
- Upgrading: nothing to do.

## 0.1.16 (2026-12-30)

- **Cross-country and alpine skiing are now two sports.** "Ski" becomes
  **Cross-country ski** (classic, skate), and **Alpine ski** is new (resort skiing,
  snowboarding, touring). Both take skis as gear.
- **Garmin's ski exports are recognised.** A GPX from Garmin Connect says
  `cross_country_skiing_ws`, `resort_skiing` and the like, which became "Workout";
  now they're the right sport, as are those words in FIT files, Strava exports and
  connected services.
- **The sport of a recorded activity can be changed** on its edit page, for a file
  that named none, or the wrong one.
- Upgrading: one migration (`e9a1c3d5f7b2`: the new sport). Activities already
  uploaded keep their sport until edited, or re-read with the new
  `fedisport reprocess --id N`.

## 0.1.15 (2026-12-29)

- **Choose what reaches your devices.** Settings → App and notifications has a list:
  new followers, follow requests, accepted requests, likes, comments and replies, new
  activities from people you follow, your own new activities, your account and
  connected services (and reports, for admins). Everything still shows in
  Notifications; the choice is only about pushes.
- **New kinds of notification:**
  - **Follow requests.** Someone asking to follow a profile that needs approval is
    now a notification, which goes away once the request is answered or withdrawn.
  - **New activities from people you follow,** here or on other servers. Off by
    default; turned on, they also show in Notifications. Once per activity, and only
    for new ones (not history, nor anything over a week old).
  - **Your own new activities, when a connected service sends one in.**
- Notifications about a connected service or the Garmin key now reach devices too
  (they skipped the push before).
- Upgrading: one migration (`d7f9b1c3e5a8`: `users.push_prefs` and the new kinds).

## 0.1.14 (2026-12-29)

- **The app on your Home Screen.** Fedisport now has a web app manifest and icons, so
  "Add to Home Screen" (iPhone, iPad, Android) and "Install" (Chrome, Edge) give an app
  that opens full screen with the server's own logo, and the right icon on Android's
  rounded and circular launchers. Settings → App and notifications says how.
- **Notifications on your devices.** Turn them on per device in Settings → App and
  notifications: likes, comments, replies, new followers and the rest arrive as push
  notifications, also when Fedisport is closed, and tapping one opens what it's about.
  On iPhone and iPad they come to the Home Screen app (iOS 16.4 or later). A burst
  becomes one summary, the app icon's badge shows the unread count, and a device whose
  push service says it's gone is forgotten. Pushes are encrypted end to end (Web Push,
  RFC 8291) and signed with a key the server makes itself (VAPID, RFC 8292): no
  account with Apple or Google is needed, and nothing to configure. The built-in privacy
  draft mentions the push services; if you wrote your own terms, add a line too.
- **Cleaner logo edges.** Logos are now scaled and composited without a faint dark
  fringe on their transparent edges (favicon, top bar, and the new icons).
- Upgrading: one migration (`c5e7a9b1d3f6`: push subscriptions, `notifications.pushed_at`
  and the VAPID key). The home-screen icons are made at startup.

## 0.1.13 (2026-12-28)

- **Connect works on the first click.** The Connect button in Settings → Connected
  services ends in a redirect to the connector, and the page only allowed forms to go
  to this server: Safari dropped the redirect silently, so it took several clicks. The
  Settings page now also allows the address of each connector that's turned on.

## 0.1.12 (2026-12-28)

- **Connectors: activities sent in by other services.** An admin can add a connector
  (Admin → Connectors): a service, run by someone they trust, that sends activities in
  for the people who link it, from a platform Fedisport can't reach by itself. People
  connect it in Settings → Connected services, choosing up front who sees new activities
  and what others see. Activities then come in by themselves, are announced like an
  upload, and show "via" the connector with the device that recorded them. Disconnecting,
  deleting the account or removing the connector tells it to let go. Links are random
  tokens: a connector never learns anyone's handle. The protocol is open and documented
  (docs: Running a server → Connectors), so anyone can write a connector.

### Upgrade notes

- One database migration (the `connectors`, `connector_links` and `connector_items`
  tables). It runs on its own at start.

## 0.1.11 (2026-12-26)

- **Pages answer `HEAD`.** Some servers making a link preview, and link checkers, ask with
  `HEAD` first, and every page refused it ("405 Method Not Allowed"). They now get the same
  answer as a normal visit, without the page itself.

## 0.1.10 (2026-12-26)

- **A year in review can be made public.** A switch on your own year page, one year at a
  time. Anyone with the link then sees the year as your followers do: the totals of your
  public and followers-only activities, never the "only me" ones. Titles and links show
  only for the activities each person may open; the rest read "a run", "a ride". The
  share picture follows, so link previews work even when your profile asks to approve
  followers. A private profile stays hidden.

### Upgrade notes

- One database migration (`users.public_years`). It runs on its own at start.

## 0.1.9 (2026-12-25)

- **Year in review.** Click the year on a profile (or on your dashboard) for the whole
  year: totals, active days and the longest streak, the busiest month, each sport with its
  average and longest activities, the year's fastest efforts, and a bar for each month.
  Each person sees only the activities they may see. The page has a picture made for
  sharing: post its link and Mastodon shows the picture with it. Past years have their own
  pages, and a profile links last year's.
- **Choose what an activity shows: map and photos, map only, or photos only.** On the edit
  page and when saving a new Garmin activity. It applies everywhere: this server's pages,
  feeds and searches by place, and the posts other servers get. You always see both.
- **The map picture follows edits.** A new title (or anything else the picture shows)
  now changes the picture on Mastodon too. The picture was redrawn here, but its link
  stayed the same, and Mastodon keeps an image whose link it already has.
- **New Garmin activities show up on the first page.** The look at Garmin happens while a
  page loads, so the first page after a while was drawn before Garmin answered, and the
  banner appeared only on the next one. The page now asks again until the answer is in.

### Upgrade notes

- One database migration (`activities.shares`). It runs on its own at start.

## 0.1.8 (2026-12-07)

- **Boosts weigh less on the server.**
  - A boost also makes every server look its author up again: their followers, following
    and outbox. These are now built once a minute per web process, not once per server.
    Counts seen by other servers may be up to a minute behind.
  - The link to the activity page is left out of the post text when strangers can't open
    the page (a profile that isn't open). Every Mastodon server fetched that link for a
    preview card and got "not found".
  - Such a "not found" no longer loads the whole activity first.
- **Edits reach Mastodon.** Changing an activity (its title, notes, photos or who can see the
  map) now shows up on Mastodon as an edit. Before, Mastodon dropped every edit, because the
  Note didn't say when it changed (`updated`), which Mastodon requires.
  - Adding, removing or captioning a photo is now an edit too. Before, it wasn't sent at all.
  - Edits and deletions go to the servers of everyone who boosted, liked or commented, as
    well as to followers' servers, the way Mastodon does it. Boosts are remembered for this
    from this version on; earlier boosts weren't kept.

### Upgrade notes

- One web process handles about 60–90 requests a second, and a boost brings about 100 a
  second for 10–20 s. Run two or three web processes if your posts get boosted (on
  Kubernetes, `replicas: 3` on the web Deployment). The uploads volume must then be
  ReadWriteMany, as in the base.

## 0.1.7 (2026-12-04)

- **Licence: Fedisport is now under the GNU AGPL, version 3 or later** (it was MIT). You can
  still use, change and share it freely; if you run a changed version for other people, you
  must offer them its source code. Releases up to 0.1.6 stay available under MIT.
- Every page links to the source code, and the new `FEDISPORT_SOURCE_URL` setting says where
  (set it if you run a changed version). The About page credits the software Fedisport is
  built on, and the documentation has a full Credits page.

## 0.1.6 (2026-12-05)

- Small version fix

## 0.1.5 (2026-12-05)

- **Rides:**
  - The speed chart shows the fast stretches. Before, it capped the scale at the
    98th percentile, about 34 km/h on a typical ride, while hovering showed more.
  - Power and cadence get their own charts and readouts, from a power meter or
    cadence sensor, with average and maximum power.
  - Temperature gets a chart too, labelled with the device that measured it (for
    example "measured by Garmin Edge 1040"). A watch on the wrist mostly measures its
    wearer, so Settings → Temperature turns it off for someone whose device reads
    them rather than the air. Earlier activities get it with `fedisport reprocess`.
- **Splits** can be every 1, 2, 5 or 10 km. Rides default to 5 km and show speed;
  the last choice is remembered per sport.
- **The home page opens on Everyone**, the first tab, also for people who follow
  someone.

## 0.1.4 (2026-12-03)

- **Smaller map pictures.** The picture attached to federated activities (and the
  share picture) is saved with 256 colours: it looks the same at a fifth of the size,
  about 200 KB instead of 1 MB. A boost makes every server that sees it download the
  picture at once; 166 servers took one picture within minutes on fedisport.no.
- **Boosts, part two:** a public activity's Note is built once and kept for a minute,
  so the crowd a boost brings (200 servers in 6 seconds) no longer fills the web
  process's CPU. Editing the activity drops the copy at once. The same crowd takes the
  photos, the map and the comments (900 requests in 20 seconds for a post with three
  photos): those now check only the activity's id and visibility instead of loading
  its whole recorded track, the comments are kept 30 seconds and the map's file name a
  minute.

## 0.1.3 (2026-12-02)

- **Gear:** activities downloaded from Garmin history no longer get today's default
  gear; it gave years of old runs to the current running shoes.
- **Federation:** a server that's down gets what was sent for about three days (nine
  tries, from a minute apart up to a day), not 15 hours; answers that won't change,
  such as 404 or 410, are no longer retried.
- **Boosts no longer stall the site.** When a Mastodon account boosts an activity,
  every server with followers there fetches it at once. Each unknown server's account
  was fetched to check its signature, holding a database connection meanwhile, which
  used up all connections for a few seconds (error pages). Public activities, their
  comments and likes now check only signers already known here, with no fetch; and
  each process keeps at most 15 database connections (was 30).
- **Updates:** the check for a new release runs every 6 hours and right after a start,
  so the notice in Admin appears within hours and goes away right after upgrading.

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
