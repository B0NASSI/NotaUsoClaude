"""Nota de Uso do Claude — widget estilo Notas Autoadesivas do Windows.

Mostra o quanto você já usou dos limites do Claude (sessão de 5 h e semana).
Só biblioteca padrão. Os tokens de login ficam em %APPDATA%\\NotaUsoClaude,
criptografados com o DPAPI do Windows; os arquivos do Claude Code não são tocados.
"""

import base64
import ctypes
import hashlib
import http.server
import json
import math
import os
import subprocess
import sys
import queue
import secrets
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from ctypes import wintypes
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlparse
import tkinter as tk

# ── Constantes ────────────────────────────────────────────────

APP_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "NotaUsoClaude")
TOKENS_PATH = os.path.join(APP_DIR, "tokens.bin")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")

CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
AUTH_URL = "https://claude.ai/oauth/authorize"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USER_AGENT = "claude-code/2.1"

POLL_SEG = 5 * 60          # o endpoint aguenta poucas consultas; 5 min é seguro
FONTE = "Segoe UI"

LIMITES = [
    ("five_hour", "Sessão atual (5 h)"),
    ("seven_day", "Semana — todos os modelos"),
    ("seven_day_opus", "Semana — Opus"),
    ("seven_day_sonnet", "Semana — Sonnet"),
]

# Cores no estilo das Notas Autoadesivas: (corpo, cabeçalho, barra, texto)
CORES = {
    "Amarelo": ("#FFF7D1", "#FFF2AB", "#E0B820", "#202020"),
    "Verde":   ("#E4F9E0", "#CBF1C4", "#5BB54D", "#202020"),
    "Rosa":    ("#FFE4F1", "#FFCCE5", "#E2669F", "#202020"),
    "Roxo":    ("#F2E6FF", "#E7CFFF", "#9B6BD8", "#202020"),
    "Azul":    ("#E2F1FF", "#CDE9FF", "#3E8FD8", "#202020"),
    "Cinza":   ("#F3F2F1", "#E0E0E0", "#8A8A8A", "#202020"),
    "Grafite": ("#696969", "#5A5A5A", "#D8D8D8", "#FFFFFF"),
    "Vermelho": ("#FFE3E0", "#FFC9C3", "#D93025", "#202020"),
}
HIST_PATH = os.path.join(APP_DIR, "historico.json")
MIN_MANUAL = 60            # segundos entre atualizações manuais (⟳)
JANELA_PROJ = {"five_hour": (7200, 1200), "seven_day": (12 * 3600, 3 * 3600)}  # (janela, tau) em s
COR_ALERTA = "#E8870E"   # >= 80 %
COR_CRITICA = "#D93025"  # >= 95 %

DIAS = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]

# Modo compacto sem fundo: esta cor vira "transparente" (o Windows a recorta).
# Quase preta, para que a borda suavizada do texto vire um contorno escuro.
COR_CHAVE = "#010203"


# ── DPAPI (criptografia do Windows atrelada ao seu usuário) ───

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(dados: bytes, proteger: bool) -> bytes:
    entrada = _Blob(len(dados), ctypes.cast(ctypes.create_string_buffer(dados, len(dados)),
                                            ctypes.POINTER(ctypes.c_char)))
    saida = _Blob()
    crypt32 = ctypes.windll.crypt32
    fn = crypt32.CryptProtectData if proteger else crypt32.CryptUnprotectData
    if not fn(ctypes.byref(entrada), None, None, None, None, 0, ctypes.byref(saida)):
        raise OSError("DPAPI falhou")
    try:
        return ctypes.string_at(saida.pbData, saida.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(saida.pbData)


# ── Processos (para aparecer só com o Claude aberto) ──────────

class _ProcEntry(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_k32.CreateMutexW.restype = wintypes.HANDLE


def claude_aberto() -> bool:
    """True se o app do Claude (claude.exe) estiver rodando."""
    snap = _k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return True  # na dúvida, mostra
    try:
        e = _ProcEntry()
        e.dwSize = ctypes.sizeof(e)
        ok = _k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            if e.szExeFile.lower() == "claude.exe":
                return True
            ok = _k32.Process32NextW(snap, ctypes.byref(e))
        return False
    finally:
        _k32.CloseHandle(snap)


# ── Ícone na bandeja do sistema (perto do relógio) ────────────

_LRESULT = ctypes.c_ssize_t
_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class _WndClass(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", _WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON), ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


class _NotifyIconData(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT),
                ("hIcon", wintypes.HICON), ("szTip", ctypes.c_wchar * 128),
                ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                ("szInfo", ctypes.c_wchar * 256), ("uVersion", wintypes.UINT),
                ("szInfoTitle", ctypes.c_wchar * 64), ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wintypes.HICON)]


class IconeBandeja:
    """Ícone na bandeja, com janela de mensagens própria numa thread separada.
    Cliques chegam na fila `eventos` como "esquerdo" / "direito"."""
    WM_BANDEJA = 0x0400 + 20
    WM_DICA = 0x0400 + 21

    def __init__(self, caminho_icone, dica):
        self.eventos = queue.Queue()
        self._icone, self._dica, self.hwnd = caminho_icone, dica, None
        u32, s32 = ctypes.windll.user32, ctypes.windll.shell32
        u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u32.DefWindowProcW.restype = _LRESULT
        u32.CreateWindowExW.restype = wintypes.HWND
        u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        u32.LoadImageW.restype = wintypes.HANDLE
        u32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                   ctypes.c_int, ctypes.c_int, wintypes.UINT]
        u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        s32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NotifyIconData)]
        threading.Thread(target=self._rodar, daemon=True).start()

    def _nid(self, flags):
        n = _NotifyIconData()
        n.cbSize, n.hWnd, n.uID, n.uFlags = ctypes.sizeof(n), self.hwnd, 1, flags
        n.uCallbackMessage, n.hIcon, n.szTip = self.WM_BANDEJA, self._hicon, self._dica[:127]
        return n

    def _rodar(self):
        u32 = ctypes.windll.user32
        hinst = _k32.GetModuleHandleW(None)
        self._proc = _WNDPROC(self._wndproc)  # manter referência viva
        wc = _WndClass(lpfnWndProc=self._proc, hInstance=hinst, lpszClassName="NotaUsoClaudeBandeja")
        u32.RegisterClassW(ctypes.byref(wc))
        self.hwnd = u32.CreateWindowExW(0, "NotaUsoClaudeBandeja", "NotaUsoClaudeBandeja", 0,
                                        0, 0, 0, 0, None, None, hinst, None)
        self._hicon = u32.LoadImageW(None, self._icone, 1, 0, 0, 0x10 | 0x40)  # arquivo, tam. padrão
        ctypes.windll.shell32.Shell_NotifyIconW(0, ctypes.byref(self._nid(0x1 | 0x2 | 0x4)))  # NIM_ADD
        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == self.WM_BANDEJA:
            if lp == 0x0202:    # WM_LBUTTONUP
                self.eventos.put("esquerdo")
            elif lp == 0x0205:  # WM_RBUTTONUP
                self.eventos.put("direito")
            return 0
        if msg == self.WM_DICA:
            ctypes.windll.shell32.Shell_NotifyIconW(1, ctypes.byref(self._nid(0x4)))  # NIM_MODIFY
            return 0
        if msg == 0x0002:  # WM_DESTROY
            ctypes.windll.shell32.Shell_NotifyIconW(2, ctypes.byref(self._nid(0)))  # NIM_DELETE
            ctypes.windll.user32.PostQuitMessage(0)
            return 0
        return ctypes.windll.user32.DefWindowProcW(hwnd, msg, wp, lp)

    def dica(self, texto):
        if texto != self._dica:
            self._dica = texto
            if self.hwnd:
                ctypes.windll.user32.PostMessageW(self.hwnd, self.WM_DICA, 0, 0)

    def remover(self):
        if self.hwnd:
            ctypes.windll.user32.PostMessageW(self.hwnd, 0x0010, 0, 0)  # WM_CLOSE → WM_DESTROY


# ── Atalhos (inicialização do Windows e área de trabalho) ─────

NOME_ATALHO = "Nota de Uso do Claude.lnk"


def _pasta_especial(csidl):
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf)
    return buf.value


def _atalho_inicializar():
    return os.path.join(_pasta_especial(0x07), NOME_ATALHO)  # CSIDL_STARTUP


def _atalho_desktop():
    return os.path.join(_pasta_especial(0x00), NOME_ATALHO)  # CSIDL_DESKTOP


def _criar_atalho(caminho):
    aqui = os.path.dirname(os.path.abspath(__file__))
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        exe = exe[:-len("python.exe")] + "pythonw.exe"  # sem janela de console
    alvo = lambda t: t.replace("'", "''")
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
          "$s.TargetPath='%s';$s.Arguments='\"%s\"';$s.WorkingDirectory='%s';"
          "$s.IconLocation='%s';$s.Save()") % (
        alvo(caminho), alvo(exe), alvo(os.path.join(aqui, "nota_uso_claude.pyw")), alvo(aqui),
        alvo(os.path.join(aqui, "icone.ico")))
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True,
                   creationflags=0x08000000, timeout=30)  # CREATE_NO_WINDOW


# ── API ───────────────────────────────────────────────────────

class ErroApi(Exception):
    def __init__(self, status, msg, retry_after=None):
        super().__init__(msg)
        self.status = status
        self.retry_after = retry_after


def _msg_erro(corpo: str) -> str:
    try:
        j = json.loads(corpo)
    except ValueError:
        return corpo[:200] or "erro desconhecido"
    err = j.get("error")
    if isinstance(err, dict):
        return err.get("message") or err.get("type") or str(err)
    return j.get("error_description") or err or str(j)[:200]


def _requisicao(url, corpo=None, token=None):
    headers = {"User-Agent": USER_AGENT}
    dados = None
    if corpo is not None:
        dados = json.dumps(corpo).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["anthropic-beta"] = "oauth-2025-04-20"
    req = urllib.request.Request(url, data=dados, headers=headers,
                                 method="POST" if dados else "GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        texto = e.read().decode(errors="replace")
        ra = e.headers.get("retry-after")
        raise ErroApi(e.code, _msg_erro(texto), int(ra) if ra and ra.isdigit() else None)
    except urllib.error.URLError as e:
        raise ErroApi(0, f"sem conexão ({e.reason})")


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Autenticacao:
    def __init__(self):
        self.tokens = self._carregar()
        self.trava = threading.Lock()

    # armazenamento
    def _carregar(self):
        try:
            with open(TOKENS_PATH, "rb") as f:
                return json.loads(_dpapi(f.read(), proteger=False))
        except Exception:
            return None

    def _salvar(self, resp):
        antigo = self.tokens or {}
        self.tokens = {
            "access_token": resp["access_token"],
            "refresh_token": resp.get("refresh_token") or antigo.get("refresh_token"),
            "expires_at": time.time() + int(resp.get("expires_in") or 3600),
        }
        os.makedirs(APP_DIR, exist_ok=True)
        with open(TOKENS_PATH, "wb") as f:
            f.write(_dpapi(json.dumps(self.tokens).encode(), proteger=True))

    def sair(self):
        self.tokens = None
        try:
            os.remove(TOKENS_PATH)
        except OSError:
            pass

    @property
    def logado(self):
        return bool(self.tokens and self.tokens.get("refresh_token"))

    # tokens
    def token_valido(self):
        with self.trava:
            if not self.tokens:
                raise ErroApi(401, "não conectado")
            if time.time() > self.tokens["expires_at"] - 120:
                self._renovar()
            return self.tokens["access_token"]

    def renovar(self):
        with self.trava:
            self._renovar()

    def _renovar(self):
        resp = _requisicao(TOKEN_URL, {
            "grant_type": "refresh_token",
            "refresh_token": self.tokens["refresh_token"],
            "client_id": CLIENT_ID,
        })
        self._salvar(resp)

    # login pelo navegador (OAuth com PKCE)
    def entrar(self):
        verificador = _b64url(secrets.token_bytes(32))
        desafio = _b64url(hashlib.sha256(verificador.encode()).digest())
        estado = secrets.token_hex(16)
        resultado = {}
        pronto = threading.Event()

        class Callback(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _pagina(self, ok, msg=""):
                titulo = "Conectado!" if ok else "Não deu certo"
                sub = "Pode fechar esta aba e voltar para a nota." if ok else msg
                html = (f"<!doctype html><meta charset=utf-8><title>Nota de Uso</title>"
                        f"<body style='font-family:Segoe UI;background:#FFF7D1;display:flex;"
                        f"align-items:center;justify-content:center;height:90vh'>"
                        f"<div style='text-align:center'><h2>{titulo}</h2><p>{sub}</p></div>")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode())

            def do_GET(self):
                u = urlparse(self.path)
                if u.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                q = parse_qs(u.query)
                if q.get("state", [None])[0] != estado:
                    self._pagina(False, "Resposta inválida (state).")
                    return
                if "error" in q:
                    resultado["erro"] = q.get("error_description", q["error"])[0]
                    self._pagina(False, resultado["erro"])
                else:
                    resultado["code"] = q.get("code", [""])[0]
                    self._pagina(True)
                pronto.set()

        servidor = http.server.HTTPServer(("127.0.0.1", 0), Callback)
        porta = servidor.server_address[1]
        threading.Thread(target=servidor.serve_forever, daemon=True).start()
        redirect = f"http://localhost:{porta}/callback"
        webbrowser.open(AUTH_URL + "?" + urlencode({
            "client_id": CLIENT_ID,
            "response_type": "code",
            "redirect_uri": redirect,
            "scope": "user:inference user:profile",
            "code_challenge": desafio,
            "code_challenge_method": "S256",
            "state": estado,
        }))
        try:
            if not pronto.wait(300):
                raise ErroApi(0, "tempo esgotado esperando o login")
        finally:
            servidor.shutdown()
        if "erro" in resultado:
            raise ErroApi(0, resultado["erro"])

        resp = _requisicao(TOKEN_URL, {
            "grant_type": "authorization_code",
            "code": resultado["code"].split("#")[0],
            "state": estado,
            "client_id": CLIENT_ID,
            "code_verifier": verificador,
            "redirect_uri": redirect,
        })
        with self.trava:
            self._salvar(resp)


# ── Formatação ────────────────────────────────────────────────

def fmt_reinicio(iso):
    if not iso:
        return ""
    try:
        alvo = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ""
    seg = (alvo - datetime.now().astimezone()).total_seconds()
    if seg <= 0:
        return "reiniciando…"
    h, m = int(seg // 3600), int(seg % 3600 // 60)
    if h >= 24:
        return f"reinicia {DIAS[alvo.weekday()]}, {alvo:%H:%M}"
    if h:
        return f"reinicia em {h} h {m:02d} min"
    return f"reinicia em {m} min"


def _parse_iso(iso):
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except (ValueError, AttributeError):
        return None


def projetar(hist, chave, pct, resets_at):
    """Estima quando o limite chega a 100% (média móvel com peso exponencial: as leituras
    recentes pesam mais). Devolve um datetime só se isso acontecer ANTES do reinício."""
    agora = time.time()
    janela, tau = JANELA_PROJ.get(chave, (7200, 1200))
    amostras = [(h["t"], h[chave]) for h in hist if h.get(chave) is not None and h["t"] >= agora - janela]
    # só vale desde o último reinício (queda de uso)
    for i in range(len(amostras) - 1, 0, -1):
        if amostras[i][1] < amostras[i - 1][1] - 3:
            amostras = amostras[i:]
            break
    if len(amostras) < 2 or amostras[-1][0] - amostras[0][0] < 600 or pct >= 100:
        return None
    # ritmo = soma(peso * pontos ganhos) / soma(peso * tempo), peso = exp(-idade / tau)
    num = den = 0.0
    for (t0, p0), (t1, p1) in zip(amostras, amostras[1:]):
        dt = t1 - t0
        if dt <= 0 or dt > 1800:   # lacuna (app fechado): não conta como ritmo
            continue
        w = math.exp(-(agora - t1) / tau)
        num += w * max(0.0, p1 - p0)
        den += w * dt
    if den <= 0 or num <= 0:
        return None
    ritmo = num / den  # pontos percentuais por segundo
    alvo = datetime.fromtimestamp(agora + (100 - pct) / ritmo).astimezone()
    reset = _parse_iso(resets_at)
    if reset and alvo >= reset:
        return None
    return alvo


def uso_por_dia(hist, dias=7):
    """% da semana consumido em cada dia (soma dos aumentos entre leituras)."""
    hoje = datetime.now().date()
    totais = {hoje.toordinal() - i: 0.0 for i in range(dias - 1, -1, -1)}
    ant = None
    for h in hist:
        s = h.get("seven_day")
        if s is None:
            continue
        if ant is not None and s > ant[1] and h["t"] - ant[0] < 6 * 3600:
            d = datetime.fromtimestamp(h["t"]).date().toordinal()
            if d in totais:
                totais[d] += s - ant[1]
        ant = (h["t"], s)
    return [(datetime.fromordinal(d), v) for d, v in totais.items()]


# ── Janela ────────────────────────────────────────────────────

class Nota(tk.Tk):
    def __init__(self):
        super().__init__()
        self.cfg = self._ler_config()
        self.auth = Autenticacao()
        self.fila = queue.Queue()
        self.dados = None
        self.ultima = None
        self.status = ""
        self.ocupado = False
        self.timer = None
        self.hist = self._ler_hist()
        self.visivel = not self.cfg.get("so_com_claude", True) or claude_aberto()

        self.overrideredirect(True)
        self.title("Nota de Uso do Claude")
        icone = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icone.ico")
        self.bandeja = None
        if os.path.exists(icone):
            self.iconbitmap(default=icone)
            try:
                self.bandeja = IconeBandeja(icone, "Uso do Claude")
            except Exception:
                self.bandeja = None
        self.after(50, self._fora_da_barra)
        self.attributes("-topmost", self.cfg.get("topmost", True))
        w, h = self.cfg.get("w", 300), self.cfg.get("h", 330)
        if "x" in self.cfg:
            self.geometry(f"{w}x{h}+{self.cfg['x']}+{self.cfg['y']}")
        else:
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            self.geometry(f"{w}x{h}+{sw - w - 40}+{sh - h - 90}")
        self.minsize(220, 160)

        self._montar()
        self._aplicar_cor()
        self._aplicar_modo()
        self.bind("<Button-1>", self._clique_compacto)
        self.bind("<B1-Motion>", self._arrasto_compacto)
        self.bind("<ButtonRelease-1>", self._soltar_compacto)
        self.bind("<Double-Button-1>", self._duplo_compacto)
        self.bind("<Button-3>", lambda e: self._menu(e.x_root, e.y_root))
        self.bind("<Enter>", lambda e: self.attributes("-alpha", 1.0))
        self.bind("<Leave>", lambda e: self.after(150, self._checar_saida))
        self.after(300, self._ler_fila)
        self.after(3000, self._vigiar_claude)
        self.after(30000, self._tique)
        if self.auth.logado and self.visivel:
            self.atualizar()

    def _fora_da_barra(self):
        """Janela de ferramenta: não aparece na barra de tarefas nem no Alt+Tab."""
        try:
            GWL_EXSTYLE, WS_EX_APPWINDOW, WS_EX_TOOLWINDOW = -20, 0x40000, 0x80
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(self.winfo_id())
            estilo = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, (estilo | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)
            self.withdraw()
            if self.visivel:
                self.after(10, self.deiconify)
        except Exception:
            pass

    def _vigiar_claude(self):
        """A cada 3 s: mostra a nota quando o Claude abre e esconde quando fecha."""
        if self.cfg.get("so_com_claude", True):
            aberto = claude_aberto()
            if aberto and not self.visivel:
                self.visivel = True
                self.deiconify()
                self.attributes("-topmost", self.cfg.get("topmost", True))
                if not self.ultima or (datetime.now() - self.ultima).total_seconds() > POLL_SEG:
                    self.atualizar()
            elif not aberto and self.visivel:
                self.visivel = False
                self._salvar_config()
                self.withdraw()
        self._manter_visivel()
        self.after(3000, self._vigiar_claude)

    def _manter_visivel(self):
        """Se a janela ficou sob a barra de tarefas (ou fora da tela), traz de volta."""
        if not self.visivel:
            return
        try:
            tela_h = self.winfo_vrootheight() + self.winfo_vrooty()
            tela_l = self.winfo_vrootx()
            tela_r = tela_l + self.winfo_vrootwidth()
            x, y, h, w = self.winfo_x(), self.winfo_y(), self.winfo_height(), self.winfo_width()
            ny, nx = y, x
            if y + h > tela_h - 48:      # 48 px ≈ barra de tarefas
                ny = max(0, tela_h - 48 - h)
            if x + w < tela_l + 40 or x > tela_r - 40:
                nx = tela_r - w - 40
            if (nx, ny) != (x, y):
                self.geometry(f"+{nx}+{ny}")
                self._salvar_config()
        except Exception:
            pass

    def _atalho(self, caminho, var):
        """Cria ou remove um atalho (.lnk) para este app, conforme a caixa do menu."""
        try:
            if var.get():
                _criar_atalho(caminho)
            elif os.path.exists(caminho):
                os.remove(caminho)
        except Exception as e:
            var.set(os.path.exists(caminho))
            self.status = f"Atalho não criado: {e}"[:80]
            self._renderizar()

    def _trocar_so_claude(self):
        self.cfg["so_com_claude"] = self._var_so_claude.get()
        self._salvar_config()

    # config
    def _ler_config(self):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _salvar_config(self):
        if self.cfg.get("compacto"):
            self.cfg.update(cx=self.winfo_x(), cy=self.winfo_y())
        else:
            self.cfg.update(x=self.winfo_x(), y=self.winfo_y(),
                            w=self.winfo_width(), h=self.winfo_height())
        os.makedirs(APP_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f)

    @property
    def tema(self):
        if self.cfg.get("cor_auto", True) and self.auth.logado and self.dados:
            return CORES[self._cor_por_uso()]
        return CORES.get(self.cfg.get("cor", "Amarelo"), CORES["Amarelo"])

    def _cor_barra(self, pct, barra, mini=False):
        """Cada barra pela sua própria porcentagem: verde < 50, amarelo < 80, laranja, vermelho."""
        if mini and self.cfg.get("mini_branco"):
            return barra  # barras brancas: sempre branco sólido, sem mudar de cor
        if not self.cfg.get("cor_auto", True):
            # cor fixa: todas as barras na mesma cor, salvo se o alerta estiver ligado
            if self.cfg.get("alerta_cor", False):
                if pct >= 95:
                    return COR_CRITICA
                if pct >= 80:
                    return COR_ALERTA
            return barra
        if pct >= 95:
            return COR_CRITICA
        if pct >= 80:
            return COR_ALERTA
        return CORES["Amarelo"][2] if pct >= 50 else CORES["Verde"][2]

    def _cor_por_uso(self):
        pcts = [float(l["utilization"]) for k in ("five_hour", "seven_day")
                for l in [self.dados.get(k)] if isinstance(l, dict) and l.get("utilization") is not None]
        maior = max(pcts, default=0)
        return "Vermelho" if maior >= 80 else "Amarelo" if maior >= 50 else "Verde"

    # histórico (uma leitura a cada atualização)
    def _ler_hist(self):
        try:
            with open(HIST_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []

    def _gravar_hist(self):
        def pct(k):
            l = (self.dados or {}).get(k)
            return float(l["utilization"]) if isinstance(l, dict) and l.get("utilization") is not None else None
        agora = time.time()
        if self.hist and agora - self.hist[-1]["t"] < 60:
            return
        self.hist.append({"t": agora, "five_hour": pct("five_hour"), "seven_day": pct("seven_day")})
        self.hist = [h for h in self.hist if h["t"] > agora - 60 * 86400]
        try:
            os.makedirs(APP_DIR, exist_ok=True)
            with open(HIST_PATH, "w", encoding="utf-8") as f:
                json.dump(self.hist, f)
        except OSError:
            pass

    def _tique(self):
        """A cada 30 s redesenha, para a contagem regressiva andar entre as consultas."""
        if self.visivel and self.dados and not self.ocupado:
            self._renderizar()
        self.after(30000, self._tique)

    # estrutura fixa: cabeçalho, corpo, rodapé
    def _montar(self):
        self.cab = tk.Frame(self, height=32)
        self.cab.pack(fill="x")
        self.cab.pack_propagate(False)
        self.titulo = tk.Label(self.cab, text="Uso do Claude", font=(FONTE, 9))
        self.titulo.pack(side="left", padx=10)
        self.btns = []
        for txt, cmd in (("✕", self.fechar), ("⋯", self._menu), ("⟳", self.atualizar_manual)):
            b = tk.Label(self.cab, text=txt, font=(FONTE, 11), width=3, cursor="hand2")
            b.pack(side="right", fill="y")
            b.bind("<Button-1>", lambda e, c=cmd: c())
            self.btns.append(b)
        for w in (self.cab, self.titulo):
            w.bind("<Button-1>", self._iniciar_arrasto)
            w.bind("<B1-Motion>", self._arrastar)
            w.bind("<ButtonRelease-1>", lambda e: self._salvar_config())

        self.corpo = tk.Frame(self)
        self.corpo.pack(fill="both", expand=True, padx=16, pady=(10, 0))

        self.rodape = tk.Frame(self)
        self.rodape.pack(fill="x", side="bottom")
        self.lbl_status = tk.Label(self.rodape, font=(FONTE, 8), anchor="w")
        self.lbl_status.pack(side="left", padx=16, pady=(0, 6))
        self.grip = tk.Label(self.rodape, text="◢", font=(FONTE, 8), cursor="size_nw_se")
        self.grip.pack(side="right", anchor="se")
        self.grip.bind("<Button-1>", self._iniciar_redim)
        self.grip.bind("<B1-Motion>", self._redimensionar)
        self.grip.bind("<ButtonRelease-1>", lambda e: (self._salvar_config(), self._renderizar()))

        # modo compacto: só as barras, sem cabeçalho nem rodapé
        self.mini = tk.Frame(self)

    # ── modo compacto e transparência ──
    def _aplicar_modo(self):
        compacto = self.cfg.get("compacto", False)
        for w in (self.cab, self.corpo, self.rodape, self.mini):
            w.pack_forget()
        self.attributes("-transparentcolor", COR_CHAVE if compacto else "")
        if compacto:
            self.configure(bg=COR_CHAVE)
            self.mini.configure(bg=COR_CHAVE)
            self.mini.pack(fill="both", expand=True)
            self.minsize(1, 1)
            if "cx" in self.cfg:
                x, y = self.cfg["cx"], self.cfg["cy"]
            else:
                x, y = self.winfo_screenwidth() - 230, self.winfo_screenheight() - 130
            self.geometry(f"+{x}+{y}")
            self._renderizar()  # já ajusta o tamanho ao conteúdo
        else:
            self._aplicar_cor()
            self.cab.pack(fill="x")
            self.rodape.pack(fill="x", side="bottom")
            self.corpo.pack(fill="both", expand=True, padx=16, pady=(10, 0))
            self.minsize(220, 160)
            w, h = self.cfg.get("w", 300), self.cfg.get("h", 330)
            if "x" in self.cfg:
                self.geometry(f"{w}x{h}+{self.cfg['x']}+{self.cfg['y']}")
            else:
                self.geometry(f"{w}x{h}")
            self._renderizar()
        self.attributes("-alpha", self._opacidade())

    def _opacidade(self):
        return self.cfg.get("opacidade", 0.7) if self.cfg.get("compacto") else 1.0

    def _alternar_compacto(self):
        self._salvar_config()
        self.cfg["compacto"] = not self.cfg.get("compacto", False)
        if self.cfg["compacto"]:
            self.cfg["topmost"] = True
            self.attributes("-topmost", True)
        self._aplicar_modo()
        self._salvar_config()

    def _trocar_opacidade(self, valor):
        self.cfg["opacidade"] = valor
        self._salvar_config()
        self.attributes("-alpha", self._opacidade())

    def _checar_saida(self):
        x, y = self.winfo_pointerxy()
        dentro = (self.winfo_rootx() <= x < self.winfo_rootx() + self.winfo_width()
                  and self.winfo_rooty() <= y < self.winfo_rooty() + self.winfo_height())
        if not dentro:
            self.attributes("-alpha", self._opacidade())

    def _clique_compacto(self, e):
        if self.cfg.get("compacto"):
            self._iniciar_arrasto(e)

    def _arrasto_compacto(self, e):
        if self.cfg.get("compacto"):
            self._arrastar(e)

    def _soltar_compacto(self, e):
        if self.cfg.get("compacto"):
            self._salvar_config()

    def _duplo_compacto(self, e):
        if self.cfg.get("compacto"):
            self._alternar_compacto()

    def _aplicar_cor(self):
        corpo, cab, _, texto = self.tema
        self.configure(bg=corpo)
        for w in (self.corpo, self.rodape, self.lbl_status, self.grip, self.mini):
            w.configure(bg=corpo)
        for w in [self.cab, self.titulo] + self.btns:
            w.configure(bg=cab)
        for w in [self.titulo, self.grip] + self.btns:
            w.configure(fg=texto)
        self.lbl_status.configure(fg=self._apagado())

    def _apagado(self):
        return "#BDBDBD" if self.cfg.get("cor") == "Grafite" else "#7A7A7A"

    # arrastar / redimensionar
    def _iniciar_arrasto(self, e):
        self._dx, self._dy = e.x_root - self.winfo_x(), e.y_root - self.winfo_y()

    def _arrastar(self, e):
        self.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    def _iniciar_redim(self, e):
        self._rx, self._ry = e.x_root, e.y_root
        self._rw, self._rh = self.winfo_width(), self.winfo_height()

    def _redimensionar(self, e):
        w = max(220, self._rw + e.x_root - self._rx)
        h = max(160, self._rh + e.y_root - self._ry)
        self.geometry(f"{w}x{h}")

    # menu ⋯
    def _menu(self, x=None, y=None):
        m = tk.Menu(self, tearoff=0)
        compacto = self.cfg.get("compacto", False)
        m.add_command(label="Voltar para a nota completa" if compacto else "Modo compacto",
                      command=self._alternar_compacto)
        m.add_command(label="Histórico de uso…", command=self._historico)
        m.add_separator()

        # Aparência
        ap = tk.Menu(m, tearoff=0)
        cores = tk.Menu(ap, tearoff=0)
        self._var_cor = tk.StringVar(value=self.cfg.get("cor", "Amarelo"))
        for nome in CORES:
            cores.add_radiobutton(label=nome, variable=self._var_cor, value=nome,
                                  command=lambda n=nome: self._trocar_cor(n))
        self._var_auto = tk.BooleanVar(value=self.cfg.get("cor_auto", True))
        ap.add_checkbutton(label="Cor automática pelo uso", variable=self._var_auto,
                           command=self._trocar_auto)
        ap.add_cascade(label="Cor fixa", menu=cores)
        self._var_alerta = tk.BooleanVar(value=self.cfg.get("alerta_cor", False))
        ap.add_checkbutton(label="Alerta laranja/vermelho (80% / 95%) na cor fixa",
                           variable=self._var_alerta, command=self._trocar_alerta)
        ap.add_separator()
        transp = tk.Menu(ap, tearoff=0)
        self._var_opac = tk.DoubleVar(value=self.cfg.get("opacidade", 0.7))
        for rotulo, v in (("Nenhuma", 1.0), ("Leve", 0.85), ("Média", 0.7), ("Forte", 0.5)):
            transp.add_radiobutton(label=rotulo, variable=self._var_opac, value=v,
                                   command=lambda v=v: self._trocar_opacidade(v))
        ap.add_cascade(label="Transparência (compacto)", menu=transp)
        self._var_branco = tk.BooleanVar(value=self.cfg.get("mini_branco", False))
        ap.add_checkbutton(label="Barras brancas (compacto)", variable=self._var_branco,
                           command=self._trocar_branco)
        ap.add_separator()
        self._var_topo = tk.BooleanVar(value=self.cfg.get("topmost", True))
        ap.add_checkbutton(label="Sempre visível", variable=self._var_topo, command=self._trocar_topo)
        m.add_cascade(label="Aparência", menu=ap)

        # Inicialização
        ini = tk.Menu(m, tearoff=0)
        self._var_so_claude = tk.BooleanVar(value=self.cfg.get("so_com_claude", True))
        ini.add_checkbutton(label="Aparecer só com o Claude aberto", variable=self._var_so_claude,
                            command=self._trocar_so_claude)
        self._var_inicio = tk.BooleanVar(value=os.path.exists(_atalho_inicializar()))
        ini.add_checkbutton(label="Abrir quando o PC ligar", variable=self._var_inicio,
                            command=lambda: self._atalho(_atalho_inicializar(), self._var_inicio))
        self._var_desk = tk.BooleanVar(value=os.path.exists(_atalho_desktop()))
        ini.add_checkbutton(label="Ícone na área de trabalho", variable=self._var_desk,
                            command=lambda: self._atalho(_atalho_desktop(), self._var_desk))
        m.add_cascade(label="Inicialização", menu=ini)

        m.add_separator()
        if self.auth.logado:
            m.add_command(label="Sair da conta", command=self._sair)
        m.add_command(label="Fechar", command=self.fechar)
        m.add_separator()
        m.add_command(label="Atualizar agora", command=self.atualizar_manual)  # último: fica ao alcance
        if x is None:
            b = self.btns[1]
            x, y = b.winfo_rootx(), b.winfo_rooty() + b.winfo_height()
        m.tk_popup(x, y)

    def _trocar_alerta(self):
        self.cfg["alerta_cor"] = self._var_alerta.get()
        self._salvar_config()
        self._renderizar()

    def _trocar_auto(self):
        self.cfg["cor_auto"] = self._var_auto.get()
        self._salvar_config()
        self._renderizar()

    def _historico(self):
        """Janela com o uso da semana por dia (% da semana consumido em cada dia)."""
        dias = uso_por_dia(self.hist)
        corpo, cab, barra, texto = self.tema
        top = tk.Toplevel(self)
        top.title("Histórico de uso")
        top.configure(bg=corpo)
        top.attributes("-topmost", True)
        tk.Label(top, text="Uso por dia — últimos 7 dias", font=(FONTE, 10, "bold"),
                 bg=corpo, fg=texto).pack(padx=14, pady=(12, 0), anchor="w")
        tk.Label(top, text="% da semana consumido (só conta com a nota aberta)", font=(FONTE, 8),
                 bg=corpo, fg=self._apagado()).pack(padx=14, anchor="w")
        W, H = 340, 140
        c = tk.Canvas(top, width=W, height=H, bg=corpo, highlightthickness=0)
        c.pack(padx=14, pady=10)
        maior = max([v for _, v in dias] + [5])
        larg = W / len(dias)
        for i, (d, v) in enumerate(dias):
            x0 = i * larg + 8
            alt = (H - 36) * v / maior
            c.create_rectangle(x0, H - 20 - alt, x0 + larg - 16, H - 20, fill=barra, width=0)
            c.create_text(x0 + (larg - 16) / 2, H - 20 - alt - 8, text=f"{v:.0f}%", font=(FONTE, 8),
                          fill=texto)
            c.create_text(x0 + (larg - 16) / 2, H - 8, text=DIAS[d.weekday()], font=(FONTE, 8),
                          fill=texto)

    def _trocar_cor(self, nome):
        self.cfg["cor"] = nome
        self.cfg["cor_auto"] = False  # escolher uma cor desliga a automática
        self._var_auto.set(False)
        self._salvar_config()
        if self.cfg.get("compacto"):
            self._renderizar()  # sem fundo: não reaplica a cor da nota
        else:
            self._aplicar_cor()
            self._renderizar()

    def _trocar_branco(self):
        self.cfg["mini_branco"] = self._var_branco.get()
        self._salvar_config()
        self._renderizar()

    def _trocar_topo(self):
        self.cfg["topmost"] = self._var_topo.get()
        self.attributes("-topmost", self.cfg["topmost"])
        self._salvar_config()

    def _sair(self):
        self.auth.sair()
        self.dados, self.status = None, ""
        self._renderizar()

    def fechar(self):
        self._salvar_config()
        if self.bandeja:
            self.bandeja.remover()  # tira o ícone antes de sair (senão fica um "fantasma")
            self.withdraw()
            self.after(200, self.destroy)
        else:
            self.destroy()

    def _clique_bandeja(self, tipo):
        if tipo == "esquerdo":
            if not self.visivel:  # escondida (Claude fechado): mostra mesmo assim
                self.visivel = True
                self.deiconify()
                self.atualizar()
            else:
                self._alternar_compacto()
            self.attributes("-topmost", self.cfg.get("topmost", True))
        else:
            self.focus_force()
            self._menu(*self.winfo_pointerxy())

    def _atualizar_dica(self):
        if not self.bandeja:
            return
        partes = []
        for chave, nome in (("five_hour", "5 h"), ("seven_day", "Semana")):
            lim = (self.dados or {}).get(chave)
            if isinstance(lim, dict) and lim.get("utilization") is not None:
                partes.append(f"{nome}: {float(lim['utilization']):.0f}%")
        self.bandeja.dica("Uso do Claude — " + " · ".join(partes) if partes else "Uso do Claude")

    # conteúdo
    def _renderizar(self):
        if self.cfg.get("compacto"):
            return self._renderizar_mini()
        for w in self.corpo.winfo_children():
            w.destroy()
        self._aplicar_cor()
        corpo, _, barra, texto = self.tema
        apagado = self._apagado()

        if not self.auth.logado:
            tk.Label(self.corpo, text="Entre com sua conta do Claude\npara ver quanto já usou.",
                     font=(FONTE, 10), bg=corpo, fg=texto, justify="left").pack(anchor="w")
            btn = tk.Label(self.corpo, text="  Entrar com o Claude  ", font=(FONTE, 10, "bold"),
                           bg=barra, fg="#FFFFFF" if self.cfg.get("cor") != "Grafite" else "#202020",
                           cursor="hand2", pady=6)
            btn.pack(anchor="w", pady=14)
            btn.bind("<Button-1>", lambda e: self._entrar())
        elif self.dados:
            largura = max(120, self.winfo_width() - 32)
            for chave, nome in LIMITES:
                lim = self.dados.get(chave)
                if not isinstance(lim, dict) or lim.get("utilization") is None:
                    continue
                pct = float(lim["utilization"])
                linha = tk.Frame(self.corpo, bg=corpo)
                linha.pack(fill="x", pady=(0, 2))
                tk.Label(linha, text=nome, font=(FONTE, 10), bg=corpo, fg=texto).pack(side="left")
                tk.Label(linha, text=f"{pct:.0f}%", font=(FONTE, 10, "bold"), bg=corpo,
                         fg=texto).pack(side="right")
                cor = self._cor_barra(pct, barra)
                c = tk.Canvas(self.corpo, height=6, width=largura, bg=corpo, highlightthickness=0)
                c.pack(fill="x")
                c.create_rectangle(0, 0, largura, 6, fill=self._misturar(corpo, texto, 0.12), width=0)
                c.create_rectangle(0, 0, largura * min(pct, 100) / 100, 6, fill=cor, width=0)
                sub = tk.Frame(self.corpo, bg=corpo)
                sub.pack(fill="x", pady=(1, 10))
                tk.Label(sub, text=fmt_reinicio(lim.get("resets_at")), font=(FONTE, 8),
                         bg=corpo, fg=apagado).pack(side="left")
                alvo = projetar(self.hist, chave, pct, lim.get("resets_at"))
                if alvo:
                    quando = (f"{alvo:%H:%M}" if alvo.date() == datetime.now().date()
                              else f"{DIAS[alvo.weekday()]} {alvo:%H:%M}")
                    tk.Label(sub, text=f"  ⚠ nesse ritmo: 100% às {quando}", font=(FONTE, 8, "bold"),
                             bg=corpo, fg="#FF8A80" if self.cfg.get("cor") == "Grafite" else COR_CRITICA
                             ).pack(side="left")
            extra = self.dados.get("extra_usage")
            if isinstance(extra, dict) and extra.get("is_enabled") and extra.get("utilization") is not None:
                tk.Label(self.corpo, text=f"Uso extra: {float(extra['utilization']):.0f}% do limite mensal",
                         font=(FONTE, 9), bg=corpo, fg=texto).pack(anchor="w")
        else:
            tk.Label(self.corpo, text="Carregando…", font=(FONTE, 10), bg=corpo,
                     fg=apagado).pack(anchor="w")

        rodape = self.status or (f"Atualizado às {self.ultima:%H:%M}" if self.ultima else "")
        self.lbl_status.configure(text=rodape)

    def _renderizar_mini(self):
        """Sem fundo: só barras e números, com contorno escuro para ler sobre qualquer coisa.
        Linha de cima = sessão de 5 h; linha de baixo = semana."""
        for w in self.mini.winfo_children():
            w.destroy()
        branco = self.cfg.get("mini_branco", False)
        barra = self.tema[2]
        if branco or self.cfg.get("cor") == "Grafite":
            barra = "#FFFFFF"
        trilho = COR_CHAVE if branco else "#3A3A3A"  # no modo branco o trilho é vazado
        fonte = (FONTE, 10, "bold")
        larg_barra, alt_linha = 110, 20

        if not self.auth.logado or not self.dados:
            msg = "Claude: entre pela nota completa" if not self.auth.logado else "Claude…"
            c = tk.Canvas(self.mini, width=230, height=alt_linha, bg=COR_CHAVE, highlightthickness=0)
            c.pack()
            self._texto_contornado(c, 2, alt_linha / 2, msg, (FONTE, 9, "bold"), "#FFFFFF")
            return self._ajustar_mini()

        linhas = [self.dados.get(k) for k in ("five_hour", "seven_day")]
        linhas = [l for l in linhas if isinstance(l, dict) and l.get("utilization") is not None]
        c = tk.Canvas(self.mini, width=larg_barra + 62, height=alt_linha * max(1, len(linhas)) + 2,
                      bg=COR_CHAVE, highlightthickness=0)
        c.pack()
        for i, lim in enumerate(linhas):
            pct = float(lim["utilization"])
            cor = self._cor_barra(pct, barra, mini=True)
            y = alt_linha * i + alt_linha / 2 + 1
            # trilho escuro com borda preta, depois o preenchimento
            c.create_rectangle(2, y - 4, 2 + larg_barra, y + 4, fill=trilho, outline="#000000")
            if pct > 0:
                c.create_rectangle(3, y - 3, 3 + (larg_barra - 2) * min(pct, 100) / 100, y + 4,
                                   fill=cor, width=0)
            self._texto_contornado(c, larg_barra + 9, y, f"{pct:.0f}%", fonte, "#FFFFFF")
        if self.status and self.status != "Atualizando…":
            self._texto_contornado(c, larg_barra + 48, alt_linha / 2 + 1, "⚠", fonte, COR_ALERTA)
        self._ajustar_mini()

    @staticmethod
    def _texto_contornado(c, x, y, txt, fonte, cor):
        for dx, dy in ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1)):
            c.create_text(x + dx, y + dy, text=txt, font=fonte, fill="#000000", anchor="w")
        c.create_text(x, y, text=txt, font=fonte, fill=cor, anchor="w")

    def _ajustar_mini(self):
        """Encolhe a janela ao tamanho do conteúdo, mantendo a posição."""
        self.update_idletasks()
        w, h = self.mini.winfo_reqwidth(), self.mini.winfo_reqheight()
        self.geometry(f"{w}x{h}+{self.winfo_x()}+{self.winfo_y()}")

    @staticmethod
    def _misturar(c1, c2, t):
        a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
        b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
        return "#" + "".join(f"{round(x + (y - x) * t):02X}" for x, y in zip(a, b))

    # trabalho em segundo plano
    def _em_fundo(self, fn):
        def rodar():
            try:
                self.fila.put(("ok", fn()))
            except ErroApi as e:
                self.fila.put(("erro", e))
            except Exception as e:  # nunca derrubar a nota
                self.fila.put(("erro", ErroApi(0, str(e))))
        threading.Thread(target=rodar, daemon=True).start()

    def _entrar(self):
        if self.ocupado:
            return
        self.ocupado = True
        self.status = "Abrindo o navegador para o login…"
        self._renderizar()
        self._em_fundo(lambda: (self.auth.entrar(), self._buscar())[1])

    def _buscar(self):
        token = self.auth.token_valido()
        try:
            return _requisicao(USAGE_URL, token=token)
        except ErroApi as e:
            if e.status == 401:
                self.auth.renovar()
                return _requisicao(USAGE_URL, token=self.auth.token_valido())
            raise

    def atualizar(self):
        if self.ocupado or not self.auth.logado or not self.visivel:
            return  # escondida não consulta; ao reaparecer, atualiza
        self.ocupado = True
        self.status = "Atualizando…"
        self.lbl_status.configure(text=self.status)
        self._em_fundo(self._buscar)

    def atualizar_manual(self):
        """Botão ⟳: no máximo uma consulta por minuto, para não estourar o limite da API."""
        if self.ultima:
            falta = MIN_MANUAL - (datetime.now() - self.ultima).total_seconds()
            if falta > 0:
                self.status = f"Aguarde {int(falta) + 1} s para atualizar de novo"
                self.lbl_status.configure(text=self.status)
                self.after(3000, self._limpar_aguarde)
                return
        self.atualizar()

    def _limpar_aguarde(self):
        if self.status.startswith("Aguarde"):
            self.status = ""
            self._renderizar()

    def _agendar(self, seg):
        if self.timer:
            self.after_cancel(self.timer)
        self.timer = self.after(int(seg * 1000), self.atualizar)

    def _ler_fila(self):
        if self.bandeja:
            try:
                while True:
                    self._clique_bandeja(self.bandeja.eventos.get_nowait())
            except queue.Empty:
                pass
        try:
            while True:
                tipo, valor = self.fila.get_nowait()
                self.ocupado = False
                if tipo == "ok":
                    self.dados, self.ultima, self.status = valor, datetime.now(), ""
                    self._gravar_hist()
                    self._salvar_config()
                    self._agendar(POLL_SEG)
                    self._atualizar_dica()
                else:
                    e = valor
                    if e.status == 429:
                        espera = max(60, e.retry_after or 120)
                        self.status = f"Muitas consultas; tento de novo em {espera // 60} min"
                        self._agendar(espera)
                    elif e.status in (400, 401) and self.auth.logado:
                        self.status = "Login expirou — entre de novo"
                        self.auth.sair()
                    else:
                        self.status = f"Erro: {e}"[:80]
                        if self.auth.logado:
                            self._agendar(POLL_SEG)
                self._renderizar()
        except queue.Empty:
            pass
        self.after(300, self._ler_fila)


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    # só uma nota por vez (o atalho de inicialização + um clique manual não duplicam)
    _trava = _k32.CreateMutexW(None, False, "Local\\NotaUsoClaude_instancia_unica")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        raise SystemExit(0)
    try:  # identidade própria na barra de tarefas (não agrupa com o ícone do Python)
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("NotaUsoClaude")
    except Exception:
        pass
    Nota().mainloop()
