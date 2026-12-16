# Shinobu — Neon Protocol

Interactive anime cyberpunk preset for Mintpaper Engine: looping video background, neon HUD
(clock, calendar, system stats), butterflies that scatter from the cursor, click effects and a
built-in music player with an equalizer.

## Controls

- Move the mouse: parallax everywhere, and butterflies flee from the cursor with a repel field.
- Click on the wallpaper: ripple effect; the first click also starts the music.
- AUDIO panel button: toggle play/pause. Volume follows the engine's wallpaper volume.
- SYSTEM panel: CPU/RAM update every 2 s from the engine; GPU appears when `nvidia-smi` is
  available (VRAM used/total and temperature).

## Files

- `index.html`, `style.css`, `app.js`
- `shinobu.mp4` (silent seamless loop), `poster.jpg`
- `music.mp3`

## Notes

- Uses the engine hooks `window.updateMouse`, `window.updateClick`, `window.updateStats` and
  `window.setFPS` (30 fps cap).
- The optional GPU stats and the RAM "used/total GB" label come with the small engine change
  included in this preset's PR. On an engine without it, the GPU row shows `sin datos` and RAM
  shows the percentage only; everything else works unchanged.
- Fan media: character artwork and the song belong to their respective owners. Included for
  personal, non-commercial wallpaper use.
