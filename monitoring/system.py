import os, shutil, subprocess, time

def read_int(path, scale=1):
    try:
        with open(path) as f: return int(f.read().strip()) / scale
    except (OSError, ValueError): return None

def system_stats():
    try: load = list(os.getloadavg())
    except OSError: load = None
    try:
        with open('/proc/meminfo') as f: mem = {x.split(':')[0]: int(x.split(':')[1].split()[0]) for x in f}
        ram = round(100 * (mem['MemTotal'] - mem['MemAvailable']) / mem['MemTotal'], 1)
    except Exception: ram = None
    try:
        with open('/proc/uptime') as f: uptime = int(float(f.read().split()[0]))
    except Exception: uptime = None
    try:
        r = subprocess.run(['vcgencmd','get_throttled'],capture_output=True,text=True,timeout=1)
        raw = r.stdout.strip().split('=')[-1]; flags = int(raw,16)
        power = {'raw':raw,'undervoltage_now':bool(flags&1),'throttled_now':bool(flags&4),'undervoltage_ever':bool(flags&0x10000)}
    except Exception: power = None
    try:
        interfaces = {}
        for name in os.listdir('/sys/class/net'):
            if name == 'lo': continue
            try:
                with open(f'/sys/class/net/{name}/statistics/rx_bytes') as f: rx=int(f.read())
                with open(f'/sys/class/net/{name}/statistics/tx_bytes') as f: tx=int(f.read())
                interfaces[name]={'rx_bytes':rx,'tx_bytes':tx}
            except OSError: pass
    except OSError: interfaces={}
    du=shutil.disk_usage('/')
    return {'cpu_temp':read_int('/sys/class/thermal/thermal_zone0/temp',1000), 'load':load, 'ram_used_pct':ram,
            'uptime':uptime,'disk':{'total':du.total,'used':du.used,'free':du.free},'power':power,'interfaces':interfaces}
