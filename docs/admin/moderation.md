# Moderation

## Reports

People report accounts, activities and comments; other servers send reports too
(ActivityPub `Flag`). Admins get a notification, and the admin icon shows a badge.
In **Admin → Reports** you can:

- **remove the comments** that were reported;
- **suspend the account**: here, the person can't sign in and disappears; someone on
  another server is cut off (what they have here is deleted, what they send is dropped);
- **send the report** to their server, without the reporter's name;
- **block their server** (opens Domain blocks);
- mark it handled, or dismiss it.

Everything admins do is in **Admin → Log**.

## Domain blocks

**Admin → Domain blocks** limits or cuts off whole servers:

- **Limit**: follows from there need approval, their comments show only to the activity's
  owner and their followers, they only notify people who follow them.
- **Suspend**: nothing comes in or goes out, and everything from there is deleted.
- **Reject media**: their pictures aren't loaded.

Import and export in Mastodon's CSV format, and **follow lists** from servers you trust:
new blocks wait for your review, or are applied at once. A list never unblocks anything.
You can publish your own list on /about and at `/api/v1/instance/domain_blocks`.

## People protect themselves too

Everyone can mute and block accounts (see the user guide), and choose who sees their
activities and maps.
