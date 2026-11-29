# Manual voice test samples

The worker uses recordings in `data/<speaker_id>/` as enrollment references. The `sample/` tree holds manual test inputs. A folder named for the target contains recordings labeled as including that speaker. Negative-control folders add a space and the literal suffix `아님` (“absent”) to the target's name. The worker never enrolls or analyzes these test files automatically. The folder identifies the speaker under test, even when the actual speaker in a negative control is unknown.

`manifest.csv` and each sample folder's `URL_목록.csv` record the source URL, expected label, file path, SHA-256 and evaluated duration. Both use UTF-8 with a byte-order mark. The label `expected=absent` marks a test of whether the target is absent. A recording labeled `unverified_speaker_mix` has multiple speakers whose exact segments have not been independently verified. A model prediction alone does not establish a speaker's identity.

## Media provenance

Samples are original videos or audio tracks copied without re-encoding. Converted 16 kHz PCM and cropped model inputs are kept outside this collection.

- Two earlier M4A controls, from seigura and CUTIE_STREET_, contain speech. The latter reproduced a false positive at 309–312 seconds with the former Anime VA threshold of 0.38.
- A third M4A has an audio track but no speech detected by VAD. Two original MP4 controls have no audio track. Neither condition counts as a successful rejection of another speaker's voice.
- The eight negative posts added on November 6, 2026 use the highest-bitrate HLS audio verified in Chrome, 128 kbps AAC. Two posts refer to the same media ID. Their files are hard links and occupy disk space once. The CSV and experiment results distinguish HLS sources from the MP4 selected by the production broker because their scores can differ.
- The Nijigaku_movie sample retains both its original MP4 and its HLS audio copied to M4A. These are two representations of the same post. Result JSON and reproduction scripts are stored under `work/experiments/`.

On November 25, 2026, 16 Discord posts confirmed to exclude the target were added, representing 13 distinct audio sources. Each AAC track was checked against the public video recorded in the production logs and copied without re-encoding. Both CSVs record the post and video sources, audio and original hashes, duration, and evidence for the absence label. Examples include a GiGO NIKKE advertisement and posts from animelo_staff and Animovie_ofc whose labels the user confirmed.
