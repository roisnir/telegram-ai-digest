# Context: Telegram AI Digest

## Glossary

### Update (עדכון)
One complete run of the digest pipeline: fetches messages from the past N hours, classifies them, and publishes a structured HTML page. Called "digest" in code and "עדכון" in Hebrew output.

### Source Message (הודעה מקורית)
The raw Telegram message as returned by Telethon — text, media type, duration (for video), and the t.me permalink. This is the ground truth. The LLM never echoes it back; the fetch layer keeps a `link → source_message` map and the renderer uses it directly.

### Big News (חדשות גדולות)
A significant story: AI-generated headline + 2–3 sentence Hebrew summary. Max 3 per section. Displayed with full treatment: heading, meta, summary, and an expandable source message bubble.

### Minor News (עדכונים קטנים)
A smaller update: headline only (no AI summary). All input messages not classified as big_news become minor_news. Displayed as a compact list, each item expandable to show the source message bubble.

### Section
One of four topical buckets every item is classified into:
- `conflict` — Gaza war, Lebanon, Iran, military ops, hostages
- `politics` — Israeli domestic politics, Knesset, legal system, parties
- `world` — global news, economy, tech, anything else
- `deep` — long articles / analyses; headline preserved verbatim, no summary

### Source Bubble (בועת מקור)
The expandable view of a Source Message in the HTML digest, collapsed by default. Renders the original message inline using Telegram's official post embed (telegram-widget.js), so text, video, and images appear as they do in Telegram. Appears in both big_news and minor_news items. When an item merges several Source Messages, they are shown together as one expandable thread. A post without text joins the story of the post with text just before it in the same channel, if that post is at most 10 minutes earlier. Otherwise it is its own Minor News item ("תמונה" / "סרטון"), in the Section of the covered post closest in time in the same channel (never `deep`; `world` if there is none).

### Media Type
Whether a Telegram message carries text only, a video (with duration), an image, or a document. Captured at fetch time and shown to the model as `[VIDEO: M:SS]` / `[IMAGE]` markers. A post without text (no letter or digit, so "#" has none) is not sent to the model: code places it afterwards (see Source Bubble). In the rendered page the media itself is shown by the Telegram embed, so no separate media label is needed.

### Further Reading Link (להמשך קריאה)
A link to a genuinely external article referenced by a Source Message — e.g. a full op-ed column hosted on another site. Extracted from `message.entities` at fetch time. Shown in a digest item only when one exists, framed as optional "further reading" (להמשך קריאה →), never as the item's source — the source is always the Source Message itself (see Source Bubble).

Explicitly NOT a Further Reading Link: a Comment Link (below).

### Comment Link
A self-referential URL that some channels append to every message, pointing back to the same post on the channel's own web mirror — usually its comments section (e.g. `abualiexpress.com/heb<id>#comments`, or the bare `abualiexpress.com/heb<id>` mirror permalink). It is the same content as the Telegram message, not an external source, so it must be excluded from Further Reading Links. Detection is by the channel's mirror-permalink pattern (host + `/heb<id>` path), not by the `#comments` fragment — matching on `#comments` alone is too fuzzy (a real external article could carry that anchor too).

### Ad Message (הודעה שיווקית)
A Source Message that is sponsored content rather than news — the source channels sell post slots, and those posts are not wanted in the digest. Detected in two steps: a message opening with the channel's sponsorship disclosure (`°תוכן שיווקי`, `°תוכן פוליטי במימון…`, `°פרסום במימון…`, `תוכן במימון…` — the pattern list lives in `_AD_MARKER_PATTERNS`), plus the single message posted immediately after it, because the disclosure marker and the ad body are usually two consecutive messages. Detection never chains past that one message. A post without text that follows an Ad Message by at most 10 minutes is part of the ad.

An Ad Message is expected to be uncovered, so the Coverage Check counts it apart from a real story the model dropped. Detection is deliberately narrow: an ad shown as a missing story is a harmless false alarm, while a real story hidden as an ad is a silent loss.

### Coverage Check (בדיקת כיסוי)
The diagnostics block at the foot of every page. Reports the raw figure (all Source Messages covered / total, kept so older pages stay comparable) alongside the adjusted content figure that excludes Ad Messages, lists the two groups of uncovered messages separately, and warns in red when real content went uncovered.
