# heos-doorbell

Plays a chime on your HEOS speakers when the UniFi doorbell is pressed, then puts
the music back how it was (Spotify included).

## How it works
1. UniFi Protect fires a webhook -> `POST /webhook/ring`.
2. The app snapshots each enabled speaker (play state, volume, mute, now playing, groups)
   and each connected Spotify account's playback.
3. It sets the per-speaker chime volume and tells every enabled speaker to play a randomly
   chosen sound from your selection (HEOS `play_stream`, fetched from this app).
4. After the sound's duration it restores volume/mute/groups, then resumes:
   - **Spotify:** via the Spotify Web API on the same device, same playlist/album, same track, same
     position. It retries for ~12 s while the speaker re-registers as a Spotify device.
   - **TV/AUX input:** re-selects the input.
   - **Other HEOS sources:** best effort, replays the queue item.
   - AirPlay can't be resumed.

## Deploy (Synology Container Manager)
1. Copy this folder to the NAS (e.g. `/volume1/docker/heos-doorbell`).
2. `cp .env.example .env` and set `HEOS_HOST` (any speaker's IP) and `PUBLIC_BASE_URL` (the NAS's LAN IP + port). Or set them as environment variables instead.
   Give the NAS and speakers fixed IPs / DHCP reservations.
3. Container Manager -> Project -> Create, point at the folder, build and start.
4. Open `http://<nas-ip>:8099`: upload a sound, tick it, press **Ring now**.

## Spotify setup (once)
1. https://developer.spotify.com/dashboard -> Create app. Redirect URI **exactly**
   `http://127.0.0.1:8099/callback` (Spotify only allows plain http on 127.0.0.1). Tick "Web API".
2. Settings -> User management: add the Spotify email of each person who'll connect (dev-mode apps only
   work for allowlisted users; the app owner needs Premium).
3. Put the app's Client ID in `SPOTIFY_CLIENT_ID`, restart.
4. In the web UI, Spotify accounts -> type a name -> **Connect account**. Approve in the tab that opens.
   You'll land on a page that won't load; copy its full address into the box and press Finish.
   Repeat for the second account. The Spotify device name must match the HEOS speaker name
   (it does by default).

## UniFi Protect
Alarm Manager -> new alarm -> trigger: the doorbell's ring -> action: Webhook ->
`POST http://<nas-ip>:8099/webhook/ring?token=<WEBHOOK_TOKEN>`.
If your Protect version lacks a ring trigger for webhooks, an HA automation on the doorbell event can
call the same URL.

## Notes
- The UI has no login; keep it on your LAN only.
- Chime volume is per speaker (slider on each card). "now" is the speaker's current volume.
- Tests: `docker run --rm -v "$PWD":/src -w /src python:3.12-slim sh -c "pip install -r requirements.txt pytest && pytest"`
