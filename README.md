# Clover's Custom Hermes Skills

Oh y'know, just some utilities and such that I've amassed over time.

## What's in here

- **[brightspace](skills/brightspace/SKILL.md)**: what's due and what your instructors have announced, pulled from the calendar and RSS feeds D2L Brightspace already gives every student. No logins or scraping, and it never writes anything back.
- **[quizlet](skills/quizlet/SKILL.md)**: grabs cards and TTS audio from Quizlet sets, folders and classes, exports them for Anki or Obsidian, and turns your own vocab lists into something Quizlet's importer will take.
- **[pinterest](skills/pinterest/SKILL.md)**: reads public pins, boards, sections, profiles, search results and "More like this" related pins, read-only and logged out. Good for getting an agent to actually look at a moodboard.
- **[tidal](skills/tidal/SKILL.md)**: track metadata, full producer and songwriter credits, synced lyrics, albums, discographies, playlists, mixes and user profiles, straight from TIDAL's JSON APIs. Public reads need no account; TIDAL developer app keys unlock search, lyrics and `@handle` profiles; a user token adds your own collection and playlist edits, and it asks before writing anything.

All four are plain Python 3.9+ scripts. Brightspace, Pinterest and TIDAL stick to the standard library; Quizlet needs `curl_cffi` to get past Cloudflare.

## Installing

The easiest way is to add the GitHub mirror as a skill tap, then install whichever ones you want:

```bash
hermes skills tap add cl0vrfi3ld/skills
hermes skills install cl0vrfi3ld/skills/<skill>
```

Each skill's setup (feed URLs, API keys, dependencies) is covered in its `SKILL.md`, and in the CLI Hermes asks for any missing environment variables the first time the skill loads.

## Licence

MIT, see [LICENSE](LICENSE).
