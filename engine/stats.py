import subprocess

NVIDIA_SMI_QUERY = [
    "nvidia-smi",
    "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
    "--format=csv,noheader,nounits",
]


def get_gpu_stats():
    """Return the first GPU's utilization/VRAM/temperature, or None on failure."""
    try:
        result = subprocess.run(
            NVIDIA_SMI_QUERY,
            capture_output=True,
            check=False,
            text=True,
            timeout=1,
        )
        if result.returncode != 0:
            return None

        first_line = result.stdout.strip().splitlines()[0]
        util, vram_used, vram_total, temp = (
            int(value.strip()) for value in first_line.split(",")
        )
        return {
            "util": util,
            "vram_used": vram_used,
            "vram_total": vram_total,
            "temp": temp,
        }
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return None
