import sys, tkinter as tk
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, r"C:\agent-test")
from main import JarvisApp
root = tk.Tk(); root.withdraw()
app = JarvisApp(root)
app._open_settings()
root.update_idletasks(); root.update()
found = []
def walk(w, depth=0):
    txt = ""
    try: txt = w.cget("text")
    except Exception: txt = ""
    found.append(f"{w.winfo_class()} text={txt!r}")
    for c in w.winfo_children(): walk(c, depth+1)
walk(root)
for line in found:
    if "Offline" in line or "OptionMenu" in line or "Menubutton" in line or "AI Mode" in line:
        print(line)
for w in root.winfo_children():
    if isinstance(w, tk.Toplevel):
        print("TOPLEVEL:", w.title()); w.destroy()
root.destroy()
print("GUI_SETTINGS_OK")
