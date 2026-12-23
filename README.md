<div align="center">

<img src="assets/mpe.png" width="96" alt="Mintpaper Engine icon">

# Mintpaper Engine

**Live wallpapers for Linux Mint: web pages that react to your mouse, and videos.**

[![Buy Me a Coffee](https://img.shields.io/badge/Buy_Me_a_Coffee-support_Mintpaper-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/bloosbrock)
![Linux Mint](https://img.shields.io/badge/Linux_Mint-22_%7C_27-87CF3E?logo=linuxmint&logoColor=white)
![Desktop](https://img.shields.io/badge/Cinnamon-X11-555)

<img src=".github/editor.png" width="800" alt="The Mintpaper editor with the Aurora wallpaper">

</div>

## What it does

- **Web wallpapers.** Anything you can build with HTML, CSS and JavaScript can be your desktop. They can follow the mouse, react to clicks and show your CPU, RAM and (on NVIDIA) GPU use.
- **Video wallpapers.** Pick any `.mp4` and it loops.
- **Every monitor on its own.** Different wallpaper, volume and FPS limit per screen.
- **Gets out of the way.** Wallpapers go quiet when a window covers them and pause when they're fully hidden. The editor shows what Mintpaper itself is using.
- **Safe switching.** A new wallpaper only replaces the old one after it has loaded.

## Install

1. Download the newest `.deb` from [Releases](https://github.com/Neppity3303/MintpaperEngine/releases).
2. Double-click it and press **Install Package**.
3. Open **Mintpaper Engine** from the menu.

Mint installs everything else it needs. If you'd rather use a terminal, run this in the folder you downloaded it to:

```bash
sudo apt install ./mintpaper-engine_*_all.deb
```

Works on Linux Mint 22 and 27 with Cinnamon on X11. Wayland isn't supported yet. Video wallpapers need working 3D graphics drivers, so they can misbehave in a virtual machine.

To remove it: `sudo apt remove mintpaper-engine`. Your settings and your own presets stay.

## Using it

Click the Mintpaper icon in the tray and choose **Open Editor**.

- Click a monitor at the top, pick a wallpaper on the left, and press **Apply**.
- **Open file…** loads a video or web page from anywhere.
- The **camera** button makes thumbnails for presets that don't have one.
- **Advanced** has "Start at login", the mouse and system stats modules, and what Mintpaper is using.

These come with it:

| Aurora | Circle | Digital Clock |
|:---:|:---:|:---:|
| <img src="presets/Aurora/poster.jpg" width="240" alt="Aurora"> | <img src="presets/circle/poster.jpg" width="240" alt="Circle"> | <img src="presets/digital_clock/poster.jpg" width="240" alt="Digital Clock"> |
| Slow northern lights | Follows your mouse, shows CPU and RAM | A big clean clock |

## Make your own wallpaper

A wallpaper is just a folder. Put yours in `~/.local/share/mintpaper/presets/` and press refresh in the editor.

```
my-wallpaper/
├── preset.json     what it is
├── index.html      the wallpaper
├── README.md       shown in the editor (optional)
└── poster.jpg      thumbnail (optional)
```

`preset.json`:

```json
{
  "name": "My Wallpaper",
  "type": "webview",
  "entry": "index.html",
  "readme": "README.md",
  "needs": ["mouse", "stats"],
  "author": "You",
  "version": "1.0",
  "description": "One line about it."
}
```

For a video, use `"type": "video"` and point `entry` at the `.mp4`.

List only what you use in `needs`, so Mintpaper doesn't do work for nothing: `"mouse"`, `"stats"` (CPU and RAM) or `"gpu"`.

### Talking to your wallpaper

Mintpaper calls these functions if your page has them:

```js
// Mouse position on this monitor, in pixels
window.updateMouse = (x, y) => {};

// Mouse button pressed or released
window.updateClick = (isPressed) => {};

// The mouse moved to another monitor
window.mouseLeave = () => {};

// Every 2 seconds
window.updateStats = (stats) => {
  stats.cpu;         // CPU use, percent
  stats.ram;         // RAM use, percent
  stats.ram_total;   // total RAM, bytes
  stats.gpu;         // GPU use, percent (NVIDIA; turn on "GPU stats" in Advanced)
  stats.vram;        // video memory use, percent (same)
  stats.gpu_temp;    // GPU temperature, °C (same, when nvidia-smi reports it)
  stats.vram_used;   // video memory used, MB (same, when reported)
  stats.vram_total;  // total video memory, MB (same, when reported)
};

// The FPS limit from the editor changed
window.setFPS = (fps) => {};
```

The [Circle preset](presets/circle/circle.html) is a small, complete example to copy from.

Only use presets from people you trust: a web wallpaper is a program running on your desktop.

## Run it from the source

```bash
git clone --single-branch --branch main https://github.com/Neppity3303/MintpaperEngine.git
cd MintpaperEngine
./setup.sh
```

Then start it with `./launch.sh`.

- **Upgraded Linux Mint and it won't start?** Run `./setup.sh` again. (The `.deb` doesn't need this.)
- **Switching to the `.deb`?** Install it and say yes when it offers to remove the old shortcuts.
- **Building the `.deb`:** commit your changes and run `./build_deb.sh`. It ends up in `dist/`.

## If something goes wrong

The log is in `~/.local/state/mintpaper/mintpaper.log`, or `startup_error.log` in the folder if you run it from the source. Add it when you [open an issue](https://github.com/Neppity3303/MintpaperEngine/issues), and say which Mint version and graphics card you have.

Want to work on Mintpaper together? Message me on Discord: **@nepputty**

## License

[Apache 2.0](LICENSE). You can use, change and share Mintpaper, also in your own projects, as long as you **credit Mintpaper Engine**: keep the [NOTICE](NOTICE) file and the copyright lines, and say what you changed.

## Support Mintpaper

Mintpaper is free. If it makes your desktop nicer, you can [buy me a coffee](https://buymeacoffee.com/bloosbrock). Thank you!
