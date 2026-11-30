# Who can join

**Admin → Site → Who can join**:

- **Only people with an invite** (default). Members invite friends from **Invites**;
  admins choose how many invites each member gets, and for how long they last.
- **Anyone can ask; admins approve.** A **Join** page asks for a handle, an email and a
  few words. Requests wait in **Admin → People**; approving makes the account and emails
  a link to set a password.
- **Anyone, at once.** The account is made straight away; the email link is the check.

Both need the bundled Keycloak with email. Against bots:

- a proof-of-work check that the browser does in a few seconds, harder when sign-ups are
  busy (`FEDISPORT_SIGNUP_POW`);
- a hidden field bots fill in;
- 3 sign-ups an hour from one address, 30 in all;
- the email link; accounts never set up are removed when the link expires.

!!! tip "Start with approval"
    Open sign-ups attract spam to any fediverse server. Approval lets you grow while
    seeing who comes.

The admin icon in the top bar shows a badge when people are waiting.
