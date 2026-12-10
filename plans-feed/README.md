# Spend Sense public plans feed

Spend Sense can optionally download public subscription-plan data for its membership interface. This page documents the public consumer contract; server-side collection and publication are maintained separately.

## Endpoint and schema

- Endpoint: `https://spendsense.wolfmark.co.uk/feed/v1/plans.json`
- Schema: [schema.json](schema.json), version 1
- Catalogue source: [../catalogue/plans.json](../catalogue/plans.json)

The feed publishes every plan in the catalogue, each with its verification state. Retired plans are included, not withheld: a member who already holds one resolves that plan and its recorded fee from the downloaded feed, so withholding the row would drop the subscription from their fee summary without telling them. A retired plan keeps `verification.status: "retired"` in the feed and is never offered for a new selection, and a retired plan is never proposed as a replacement for an existing one. The public plan catalogue remains the source of plan details.

The request contains no local usage history, account identifiers, membership records or credentials. As with any HTTPS request, the service can see standard connection metadata such as the source IP address, and may derive anonymous aggregate request statistics; those statistics are not linked to plugin usage or an account. The plugin validates each response before showing it and keeps locally stored membership data under the user's control. When Live Updates is disabled, no request is made and the plugin falls back to its bundled catalogue plus any already-downloaded cache.
