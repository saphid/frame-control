"""Keep an opt-in shortcut in the SteamVR bar for the lifetime of our panel."""
import threading

from frame_steam import Fail, Page


BAR = 'valve.steam.gamepadui.bar'
INTERVAL = 1

# Place a normal flex item at the end, away from the avatar and other launchers.
# Never cover Steam controls. A lease removes the button if the service disappears.
INSTALL = r'''(() => {
  if (new URL(location.href).searchParams.get('vrOverlayKey') !== 'valve.steam.gamepadui.bar') return false;
  const id = 'frame-control-dashboard-shortcut';
  let button = document.getElementById(id);
  if (button && button.dataset.frameControlShortcut !== '1') return false;
  let bar = document.querySelector('img.avatar')?.parentElement;
  while (bar && bar !== document.body) {
    const style = getComputedStyle(bar);
    if (style.display.endsWith('flex') && style.flexDirection.startsWith('row') &&
        bar.children.length > 1 && bar.clientWidth > 160) break;
    bar = bar.parentElement;
  }
  if (!bar || bar === document.body) {
    button?.remove();
    return false;
  }
  if (!button) {
    button = document.createElement('button');
    button.id = id;
    button.dataset.frameControlShortcut = '1';
    button.type = 'button';
    button.textContent = 'FC';
    button.title = 'Open Frame Control';
    button.setAttribute('aria-label', button.title);
    Object.assign(button.style, {
      flex: '0 0 46px', height: '44px', alignSelf: 'center', margin: '0 5px',
      padding: '0', border: '1px solid #7ac9ff', borderRadius: '12px',
      background: '#173954', color: 'white', font: 'bold 17px system-ui', cursor: 'pointer'
    });
    button.addEventListener('click', () => { button.dataset.open = '1'; });
    const timer = setInterval(() => {
      if (!button.isConnected || Date.now() > Number(button.dataset.frameControlExpires)) {
        button.remove();
        clearInterval(timer);
      }
    }, 1000);
  }
  if (button.parentElement !== bar) bar.appendChild(button);
  // A neighbour's tooltip may extend vertically past the row.
  const slot = button.getBoundingClientRect(), row = bar.getBoundingClientRect();
  if (bar.scrollWidth > bar.clientWidth || slot.top < row.top || slot.bottom > row.bottom ||
      slot.left < 0 || slot.right > innerWidth) {
    button.remove();
    return false;
  }
  button.dataset.frameControlExpires = String(Date.now() + 10000);
  const requested = button.dataset.open === '1';
  delete button.dataset.open;
  return requested;
})()'''

REMOVE = r'''(() => {
  const button = document.getElementById('frame-control-dashboard-shortcut');
  if (button?.dataset.frameControlShortcut === '1') button.remove();
})()'''


class Shortcut:
    def __init__(self, enabled_path, show_panel):
        self.enabled_path = enabled_path
        self.show_panel = show_panel
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name='frame-control-bar-shortcut', daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stopped.set()
        self.thread.join(timeout=2)

    def _enabled(self):
        return (not self.stopped.is_set() and self.enabled_path.is_file()
                and not self.enabled_path.is_symlink())

    def _run(self):
        while not self.stopped.is_set():
            if self._enabled():
                try:
                    with Page(overlay_key=BAR) as page:
                        page.sock.settimeout(2)
                        while self._enabled():
                            # The only information accepted from Steam is a click.
                            # The runtime fixes the command and the overlay key.
                            if page.eval(INSTALL) is True and self._enabled():
                                self.show_panel()
                            self.stopped.wait(INTERVAL)
                        page.eval(REMOVE)
                except (OSError, Fail, ValueError, RuntimeError):
                    # Steam can disappear during a reload. Rediscover the page next time.
                    pass
            self.stopped.wait(INTERVAL)
