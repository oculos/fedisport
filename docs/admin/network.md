# The Fedisport network

## The update check

Once a day your server asks `api.joinfedisport.org` whether a newer Fedisport is out,
and Admin shows a banner when it is. Only the version is sent; nothing identifies your
server, and no record is kept. Turn it off with `FEDISPORT_UPDATE_CHECK=false`.

## Joining

**Admin → Site → The Fedisport network**. Joining:

1. your server proves its domain (a one-time token at `/.well-known/fedisport-hub`);
2. you confirm the contact email from a link;
3. you hear about releases and security fixes by email;
4. if you ticked it, your server is listed on
   [joinfedisport.org](https://joinfedisport.org/servers/), with its name, description,
   number of people and whether it takes sign-ups (from its public NodeInfo).

Change the listing or leave from the same place, or with the link in any email from the
network. Leaving deletes what it kept.
