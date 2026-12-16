(() => {
    'use strict';

    const MAX_FPS = 30;
    const MONTHS = [
        'ENERO', 'FEBRERO', 'MARZO', 'ABRIL', 'MAYO', 'JUNIO',
        'JULIO', 'AGOSTO', 'SEPTIEMBRE', 'OCTUBRE', 'NOVIEMBRE', 'DICIEMBRE',
    ];
    const WEEKDAYS = ['DOM', 'LUN', 'MAR', 'MIÉ', 'JUE', 'VIE', 'SÁB'];
    const REPEL_RADIUS = 110;
    const REPEL_PUSH = 0.55;
    const REPEL_MAX = 3.2;
    const FLEE_FRICTION = 0.94;
    const FLEE_FLAP_BOOST = 0.9;
    const FLEE_TURN = 0.12;

    let targetFPS = MAX_FPS;
    let paused = false;
    let lastTime = 0;
    let frameAccumulator = 0;

    let lastCalendarKey = '';
    let mouseX = window.innerWidth / 2;
    let mouseY = window.innerHeight / 2;
    let canvasOffsetX = 0;
    let canvasOffsetY = 0;

    const video = document.getElementById('bg-video');
    const bgm = document.getElementById('bgm');
    const canvasEl = document.getElementById('butterflies');
    const vizEl = document.getElementById('viz-canvas');
    const vizPanel = document.getElementById('visualizer');
    const hudEl = document.getElementById('hud');
    let butterflies = [];
    let musicVolume = 0.5;
    let musicStarted = false;
    let userPaused = false;
    let audioCtx = null;
    let analyser = null;
    let freqData = null;
    let audioRetry = 0;

    window.setFPS = (fps) => {
        const value = Number(fps) || MAX_FPS;
        targetFPS = Math.min(Math.max(value, 1), MAX_FPS);
    };

    window.updateMouse = (x, y) => {
        const dpr = window.devicePixelRatio || 1;
        mouseX = (Number(x) || 0) / dpr;
        mouseY = (Number(y) || 0) / dpr;
        applyParallax();
    };

    window.updateClick = (pressed) => {
        if (!pressed) {
            return;
        }
        const hit = document.elementFromPoint(mouseX, mouseY);
        const control = hit && hit.closest ? hit.closest('.viz-btn') : null;
        if (control) {
            if (control.id === 'bgm-toggle') {
                toggleMusic();
            }
            return;
        }
        spawnRipple();
        playMusic();
    };
    window.updateStats = renderStats;
    window.debugButterflies = () => butterflies.map((b) => ({
        x: b.x,
        y: b.y,
        vx: b.vx + b.fx,
        vy: b.vy + b.fy,
        angle: b.angle,
    }));
    window.debugRepelOrigin = () => ({
        x: mouseX - canvasOffsetX,
        y: mouseY - canvasOffsetY,
    });
    window.updateVolume = (value) => {
        const pct = Number(value);
        if (!Number.isFinite(pct)) {
            return;
        }
        musicVolume = Math.min(Math.max(pct / 100, 0), 1);
        if (bgm) {
            bgm.volume = musicVolume;
        }
    };

    function startMusic() {
        ensureAudio();
        bgm.volume = musicVolume;
        const started = bgm.play();
        if (started && typeof started.then === 'function') {
            started.then(() => {
                musicStarted = true;
            }).catch(() => {});
        } else {
            musicStarted = true;
        }
    }

    function playMusic() {
        if (!bgm || musicStarted) {
            return;
        }
        startMusic();
    }

    function toggleMusic() {
        if (!bgm) {
            return;
        }
        if (bgm.paused) {
            startMusic();
            userPaused = false;
        } else {
            bgm.pause();
            userPaused = true;
        }
    }

    function refreshPlayState() {
        if (vizPanel) {
            vizPanel.classList.toggle('playing', Boolean(bgm && !bgm.paused));
        }
    }

    function ensureAudio() {
        if (!bgm) {
            return;
        }
        if (!audioCtx) {
            const AudioCtx = window.AudioContext || window.webkitAudioContext;
            if (!AudioCtx) {
                return;
            }
            try {
                audioCtx = new AudioCtx();
            } catch (err) {
                audioCtx = null;
                return;
            }
        }
        if (audioCtx.state === 'running') {
            attachAnalyser();
        } else {
            audioCtx.resume().then(() => {
                if (audioCtx && audioCtx.state === 'running') {
                    attachAnalyser();
                }
            }).catch(() => {});
        }
    }

    function attachAnalyser() {
        if (analyser || !audioCtx || !bgm) {
            return;
        }
        try {
            const source = audioCtx.createMediaElementSource(bgm);
            analyser = audioCtx.createAnalyser();
            analyser.fftSize = 256;
            analyser.smoothingTimeConstant = 0.82;
            source.connect(analyser);
            analyser.connect(audioCtx.destination);
            freqData = new Uint8Array(analyser.frequencyBinCount);
        } catch (err) {
            analyser = null;
            freqData = null;
        }
    }

    if (bgm) {
        bgm.addEventListener('play', refreshPlayState);
        bgm.addEventListener('pause', refreshPlayState);
    }
    refreshPlayState();

    document.addEventListener('wallpaperPause', (event) => {
        paused = Boolean(event.detail);
        document.body.classList.toggle('paused', paused);
        if (!paused) {
            if (userPaused && bgm) {
                bgm.pause();
            } else {
                playMusic();
            }
        }
    });

    if (video) {
        video.play().catch(() => {});
    }
    playMusic();

    // --- HUD: calendar, clock, date ---

    function renderCalendar(now) {
        const el = document.getElementById('calendar');
        if (!el) {
            return;
        }
        const year = now.getFullYear();
        const month = now.getMonth();
        const firstDay = new Date(year, month, 1);
        const startOffset = (firstDay.getDay() + 6) % 7;
        const daysInMonth = new Date(year, month + 1, 0).getDate();

        let html = `<div class="cal-title">${MONTHS[month]} ${year}</div>`;
        html += '<div class="cal-grid">';
        for (const day of ['L', 'M', 'X', 'J', 'V', 'S', 'D']) {
            html += `<div class="cal-dow">${day}</div>`;
        }
        for (let i = 0; i < startOffset; i += 1) {
            html += '<div class="cal-empty"></div>';
        }
        for (let day = 1; day <= daysInMonth; day += 1) {
            const today = day === now.getDate() ? ' today' : '';
            html += `<div class="cal-day${today}">${day}</div>`;
        }
        html += '</div>';
        el.innerHTML = html;
    }

    function tickClock(now) {
        const clockEl = document.getElementById('clock');
        const dateEl = document.getElementById('date');
        const hh = String(now.getHours()).padStart(2, '0');
        const mm = String(now.getMinutes()).padStart(2, '0');
        if (clockEl) {
            clockEl.textContent = `${hh}:${mm}`;
        }
        if (dateEl) {
            dateEl.textContent =
                `${WEEKDAYS[now.getDay()]} ${now.getDate()} ${MONTHS[now.getMonth()]} ${now.getFullYear()}`;
        }
    }

    function tickHud() {
        const now = new Date();
        tickClock(now);
        const calendarKey = `${now.getFullYear()}-${now.getMonth()}-${now.getDate()}`;
        if (calendarKey !== lastCalendarKey) {
            lastCalendarKey = calendarKey;
            renderCalendar(now);
        }
    }

    tickHud();
    setInterval(tickHud, 1000);

    // --- HUD: stats ---

    function setBar(key, value, text) {
        const fill = document.getElementById(`${key}-bar`);
        const label = document.getElementById(`${key}-value`);
        const pct = Number(value);
        const valid = Number.isFinite(pct);
        if (fill) {
            fill.style.width = valid ? `${Math.max(0, Math.min(100, pct))}%` : '0%';
        }
        if (label) {
            if (text) {
                label.textContent = text;
            } else {
                label.textContent = valid ? `${Math.round(pct)}%` : 'N/A';
            }
        }
    }

    function ramLabel(data) {
        const total = Number(data.ram_total);
        const pct = Number(data.ram);
        if (!Number.isFinite(total) || total <= 0 || !Number.isFinite(pct)) {
            return '';
        }
        const usedGB = (total * pct) / 100 / 1024 ** 3;
        const totalGB = Math.ceil(total / 1024 ** 3);
        return `${usedGB.toFixed(1).replace('.', ',')}/${totalGB} GB`;
    }

    function renderStats(stats) {
        const data = stats || {};
        setBar('cpu', data.cpu);
        setBar('ram', data.ram, ramLabel(data));

        const gpu = data.gpu || null;
        const detail = document.getElementById('gpu-detail');
        if (gpu && Number.isFinite(Number(gpu.util))) {
            setBar('gpu', gpu.util);
            if (detail) {
                detail.textContent =
                    `${gpu.vram_used}/${gpu.vram_total} MB · ${gpu.temp}°C`;
            }
        } else {
            setBar('gpu', NaN);
            if (detail) {
                detail.textContent = 'sin datos';
            }
        }
    }

    // --- Effects: parallax, ripples, butterflies ---

    function applyParallax() {
        const dx = (mouseX / window.innerWidth - 0.5) * 2;
        const dy = (mouseY / window.innerHeight - 0.5) * 2;
        if (video) {
            video.style.transform = `translate3d(${dx * 10}px, ${dy * 6}px, 0) scale(1.06)`;
        }
        if (canvasEl) {
            canvasOffsetX = dx * 20;
            canvasOffsetY = dy * 12;
            canvasEl.style.transform = `translate3d(${canvasOffsetX}px, ${canvasOffsetY}px, 0)`;
        }
        if (hudEl) {
            hudEl.style.transform = `translate3d(${dx * 3}px, ${dy * 2}px, 0)`;
        }
    }

    function spawnRipple() {
        const layer = document.getElementById('ripple-layer');
        if (!layer) {
            return;
        }
        const ripple = document.createElement('div');
        ripple.className = 'ripple';
        ripple.style.left = `${mouseX}px`;
        ripple.style.top = `${mouseY}px`;
        ripple.addEventListener('animationend', () => ripple.remove());
        setTimeout(() => ripple.remove(), 1000);
        layer.appendChild(ripple);
    }

    function resizeCanvas() {
        if (canvasEl) {
            const dpr = window.devicePixelRatio || 1;
            canvasEl.width = Math.round(window.innerWidth * dpr);
            canvasEl.height = Math.round(window.innerHeight * dpr);
            initButterflies();
        }
        if (vizEl) {
            const dpr = window.devicePixelRatio || 1;
            const rect = vizEl.getBoundingClientRect();
            vizEl.width = Math.round((rect.width || 268) * dpr);
            vizEl.height = Math.round((rect.height || 44) * dpr);
        }
    }

    function initButterflies() {
        const width = window.innerWidth;
        const height = window.innerHeight;
        butterflies = Array.from({ length: 14 }, () => ({
            x: Math.random() * width,
            y: Math.random() * height,
            vx: (Math.random() - 0.5) * 0.7,
            vy: (Math.random() - 0.5) * 0.45,
            fx: 0,
            fy: 0,
            angle: (Math.random() - 0.5) * 0.6,
            size: 4.5 + Math.random() * 4.5,
            phase: Math.random() * Math.PI * 2,
            speed: 0.04 + Math.random() * 0.05,
            cyan: Math.random() > 0.6,
        }));
    }

    function drawWingPair(ctx, s, ws, dir) {
        ctx.beginPath();
        ctx.moveTo(dir * 0.10 * s * ws, -0.20 * s);
        ctx.bezierCurveTo(
            dir * 0.55 * s * ws, -1.05 * s,
            dir * 1.15 * s * ws, -0.95 * s,
            dir * 1.05 * s * ws, -0.30 * s,
        );
        ctx.bezierCurveTo(
            dir * 0.95 * s * ws, 0.05 * s,
            dir * 0.45 * s * ws, 0.10 * s,
            dir * 0.12 * s * ws, 0.02 * s,
        );
        ctx.closePath();
        ctx.fill();
        ctx.beginPath();
        ctx.moveTo(dir * 0.08 * s * ws, 0.05 * s);
        ctx.bezierCurveTo(
            dir * 0.55 * s * ws, 0.10 * s,
            dir * 0.85 * s * ws, 0.55 * s,
            dir * 0.55 * s * ws, 0.85 * s,
        );
        ctx.bezierCurveTo(
            dir * 0.25 * s * ws, 1.05 * s,
            dir * 0.02 * s * ws, 0.55 * s,
            dir * 0.02 * s * ws, 0.18 * s,
        );
        ctx.closePath();
        ctx.fill();
    }

    function drawButterflies() {
        if (!canvasEl) {
            return;
        }
        const ctx = canvasEl.getContext('2d');
        if (!ctx) {
            return;
        }
        const dpr = window.devicePixelRatio || 1;
        const width = window.innerWidth;
        const height = window.innerHeight;
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        ctx.clearRect(0, 0, canvasEl.width, canvasEl.height);
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        for (const b of butterflies) {
            b.fx *= FLEE_FRICTION;
            b.fy *= FLEE_FRICTION;
            const dx = b.x + canvasOffsetX - mouseX;
            const dy = b.y + canvasOffsetY - mouseY;
            const dist = Math.hypot(dx, dy);
            if (dist < REPEL_RADIUS) {
                const d = Math.max(dist, 1);
                const push = (1 - d / REPEL_RADIUS) ** 2 * REPEL_PUSH;
                if (dist < 1) {
                    b.fx += Math.sin(b.angle) * push;
                    b.fy -= Math.cos(b.angle) * push;
                } else {
                    b.fx += (dx / d) * push;
                    b.fy += (dy / d) * push;
                }
            }
            const fleeMag = Math.hypot(b.fx, b.fy);
            if (fleeMag > REPEL_MAX) {
                b.fx = (b.fx / fleeMag) * REPEL_MAX;
                b.fy = (b.fy / fleeMag) * REPEL_MAX;
            }
            b.phase += b.speed * (1 + Math.min(fleeMag, REPEL_MAX) * FLEE_FLAP_BOOST);
            b.x += b.vx + b.fx;
            b.y += b.vy + b.fy;
            if (b.x < -24) {
                b.x = width + 24;
            } else if (b.x > width + 24) {
                b.x = -24;
            }
            if (b.y < -24) {
                b.y = height + 24;
            } else if (b.y > height + 24) {
                b.y = -24;
            }

            const flap = Math.abs(Math.sin(b.phase));
            const color = b.cyan ? '#22e6ff' : '#b026ff';
            const s = b.size;
            const ws = 0.35 + 0.65 * flap;

            let target = Math.atan2(b.vy + b.fy, b.vx + b.fx) + Math.PI / 2;
            let angleDiff = target - b.angle;
            angleDiff = Math.atan2(Math.sin(angleDiff), Math.cos(angleDiff));
            b.angle += angleDiff * FLEE_TURN;

            ctx.save();
            ctx.translate(b.x, b.y);
            ctx.rotate(b.angle);
            ctx.shadowBlur = 12;
            ctx.shadowColor = color;
            ctx.fillStyle = color;

            ctx.globalAlpha = 0.55 + flap * 0.35;
            drawWingPair(ctx, s, ws, 1);
            ctx.globalAlpha = 0.40 + flap * 0.30;
            drawWingPair(ctx, s, ws, -1);

            ctx.globalAlpha = 0.85;
            ctx.beginPath();
            ctx.ellipse(0, 0, 0.07 * s, 0.42 * s, 0, 0, Math.PI * 2);
            ctx.fill();
            ctx.beginPath();
            ctx.arc(0, -0.42 * s, 0.11 * s, 0, Math.PI * 2);
            ctx.fill();

            ctx.globalAlpha = 0.60;
            ctx.strokeStyle = color;
            ctx.lineWidth = Math.max(0.5, 0.06 * s);
            ctx.beginPath();
            ctx.moveTo(0, -0.42 * s);
            ctx.quadraticCurveTo(0.18 * s, -0.75 * s, 0.42 * s, -0.95 * s);
            ctx.moveTo(0, -0.42 * s);
            ctx.quadraticCurveTo(-0.18 * s, -0.75 * s, -0.42 * s, -0.95 * s);
            ctx.stroke();
            ctx.restore();
        }
    }

    function drawVisualizer() {
        if (!vizEl) {
            return;
        }
        const ctx = vizEl.getContext('2d');
        if (!ctx) {
            return;
        }
        const dpr = window.devicePixelRatio || 1;
        const width = vizEl.width / dpr;
        const height = vizEl.height / dpr;
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, width, height);

        if (analyser) {
            analyser.getByteFrequencyData(freqData);
        }
        const BARS = 28;
        const gap = 3;
        const barWidth = (width - gap * (BARS - 1)) / BARS;
        const gradient = ctx.createLinearGradient(0, height, 0, 0);
        gradient.addColorStop(0, 'rgba(176, 38, 255, 0.9)');
        gradient.addColorStop(1, 'rgba(34, 230, 255, 0.95)');
        ctx.fillStyle = gradient;
        ctx.shadowBlur = 8;
        ctx.shadowColor = 'rgba(176, 38, 255, 0.75)';
        for (let i = 0; i < BARS; i += 1) {
            let level = 0;
            if (analyser && freqData) {
                const bin = Math.min(freqData.length - 1, 1 + Math.round((i / (BARS - 1)) * 56));
                level = freqData[bin] / 210;
            }
            const barHeight = Math.max(2, Math.min(1, level) * (height - 3));
            const x = i * (barWidth + gap);
            ctx.fillRect(x, height - barHeight, barWidth, barHeight);
        }
    }

    // --- Render loop with 30 fps cap ---

    function render(now) {
        requestAnimationFrame(render);
        if (paused) {
            lastTime = now;
            return;
        }

        if (!lastTime) {
            lastTime = now;
        }
        frameAccumulator += now - lastTime;
        lastTime = now;

        const interval = 1000 / targetFPS;
        if (frameAccumulator + 0.5 < interval) {
            return;
        }
        frameAccumulator %= interval;

        drawButterflies();
        drawVisualizer();

        if (!analyser) {
            audioRetry += 1;
            if (audioRetry >= 60) {
                audioRetry = 0;
                ensureAudio();
            }
        }
    }

    resizeCanvas();
    applyParallax();
    window.addEventListener('resize', resizeCanvas);

    requestAnimationFrame(render);
})();
