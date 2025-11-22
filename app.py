#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Mini coletor de bounces via /var/log/mail.log em VPS
GUI estilo aba Provisionar (CustomTkinter).

- Campo: usuário SSH comum (ex: ubuntu / root)
- Campo: intervalo fixo (30, 60, 90, 120 segundos) entre leituras de mail.log
- Caixa: VPS no formato ip;senha (uma por linha)
         ou ip;usuario;senha para sobrescrever o usuário comum
- Botões:
    * Check VPS          -> testa conexões em paralelo
    * Coletar bounces    -> cria uma thread por VPS para ler mail.log
    * Parar              -> sinaliza parada de todas as threads
- Log inferior fino com mensagens resumidas
- Saída: invalidos.txt na mesma pasta do script
- Preparado para ícone "icon.ico" (PyInstaller / Windows)

Requisitos:
    pip install paramiko customtkinter
"""

from __future__ import annotations

import logging
import time
import threading
import queue
import socket
from pathlib import Path
from typing import List, Tuple

import paramiko
import customtkinter as ctk

# -------------------------------------------------------------------
# Paramiko: silenciar stack traces de transporte
# -------------------------------------------------------------------
logging.getLogger("paramiko").setLevel(logging.CRITICAL)

# -------------------------------------------------------------------
# Config / FS
# -------------------------------------------------------------------
socket.setdefaulttimeout(30)

APP_DIR = Path(__file__).resolve().parent
INVALIDOS_FILE = APP_DIR / "invalidos.txt"

# intervalos disponíveis
INTERVALOS_FIXOS = ["30", "60", "90", "120"]
INTERVALO_PADRAO = 30  # segundos entre leituras de mail.log

# lock global para escrita no arquivo (evita linhas coladas/quebradas)
FILE_LOCK = threading.Lock()

# contador global de bounces
TOTAL_BOUNCES = 0
BOUNCES_LOCK = threading.Lock()


def ensure_files():
    try:
        if not INVALIDOS_FILE.exists():
            INVALIDOS_FILE.write_text("", encoding="utf-8")
    except Exception:
        pass


def atomic_append_line(path: Path, line: str):
    """Append de 1 linha com lock global (thread-safe)."""
    with FILE_LOCK:
        try:
            with open(path, "a", encoding="utf-8", errors="ignore") as f:
                f.write(line.rstrip("\n") + "\n")
        except Exception:
            pass


# -------------------------------------------------------------------
# Logger em fila para GUI (limitado pra não travar)
# -------------------------------------------------------------------
class Logger:
    def __init__(self, max_msgs: int = 2000):
        # fila limitada (se encher, descartamos mensagens mais antigas)
        self._q: "queue.Queue[str]" = queue.Queue(maxsize=max_msgs)
        self._lock = threading.Lock()

    def add(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self._lock:
            try:
                self._q.put_nowait(line)
            except queue.Full:
                # se estiver cheio, remove um antigo e tenta de novo
                try:
                    self._q.get_nowait()
                except Exception:
                    pass
                try:
                    self._q.put_nowait(line)
                except Exception:
                    pass

    def drain(self, limit: int = 200) -> List[str]:
        """Retorna até 'limit' mensagens por vez para não travar a GUI."""
        out: List[str] = []
        for _ in range(limit):
            try:
                out.append(self._q.get_nowait())
            except Exception:
                break
        return out


LOGGER = Logger()


# -------------------------------------------------------------------
# Validação simples de e-mail (só pra descartar lixo óbvio)
# -------------------------------------------------------------------
def is_valid_email_simple(addr: str) -> bool:
    addr = addr.strip()
    if not addr:
        return False
    if " " in addr:
        return False
    if addr.count("@") != 1:
        return False
    local, domain = addr.split("@", 1)
    if not local or not domain:
        return False
    if "." not in domain:
        return False
    for ch in "<>,;\"'()[]{}":
        if ch in addr:
            return False
    if len(addr) > 254:
        return False
    return True


# -------------------------------------------------------------------
# Script remoto: lê mail.log (e arquivos rotacionados) e imprime e-mails
# -------------------------------------------------------------------
MAIL_LOG_SCRIPT = r"""#!/usr/bin/env python3
import os, re, sys, json

LOG_FILES = ["/var/log/mail.log", "/var/log/mail.log.1"]
STATE_FILE = "/tmp/mail_log_invalids.state"

STATUS_RE = re.compile(r"status=(?:bounced|deferred)", re.IGNORECASE)
TO_RE = re.compile(r"to=<([^>]+)>", re.IGNORECASE)

KEYWORDS = [
    "user unknown", "unknown user", "no such user", "no such recipient",
    "no such person", "no such address", "no mailbox here",
    "mailbox unavailable", "mailbox not found", "mailbox does not exist",
    "mailbox unknown", "mailbox disabled", "mailbox inactive",
    "not a valid mailbox", "invalid recipient", "invalid mailbox",
    "invalid address", "undeliverable address", "lookup failed",
    "recipient not found", "recipient unknown", "unknown recipient",
    "recipient address invalid", "not local recipient",
    "bad destination mailbox address", "user invalid",
    "does not match an account", "host or domain name not found",
    "host not found", "no data record of requested type", "nullmx",
]

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        files = data.get("files")
        return files if isinstance(files, dict) else {}
    except Exception:
        return {}

def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"files": state}, f)
    os.replace(tmp, STATE_FILE)

def is_invalid_bounce(line: str) -> bool:
    l = line.lower()
    if not STATUS_RE.search(l):
        return False
    for kw in KEYWORDS:
        if kw in l:
            return True
    return False

def process_file(path: str, offset: int):
    emails = []
    try:
        size = os.path.getsize(path)
    except OSError:
        return offset, emails

    if offset > size:
        offset = 0

    try:
        with open(path, "rb") as fh:
            if offset:
                try:
                    fh.seek(offset)
                except Exception:
                    fh.seek(0)
                    offset = 0
            for raw in fh:
                line = raw.decode("utf-8", "ignore")
                if not is_invalid_bounce(line):
                    continue
                m = TO_RE.search(line)
                if not m:
                    continue
                addr = m.group(1).strip()
                if not addr:
                    continue
                emails.append(addr)
            new_off = fh.tell()
    except OSError:
        return offset, emails

    return new_off, emails

def main():
    state = load_state()
    updated_state = {}
    collected = []

    for path in LOG_FILES:
        if not os.path.isfile(path):
            continue
        file_state = state.get(path) if isinstance(state, dict) else {}
        offset = int((file_state or {}).get("offset") or 0)
        new_offset, emails = process_file(path, offset)
        if emails:
            collected.extend(emails)
        updated_state[path] = {"offset": new_offset}

    if updated_state:
        save_state(updated_state)

    for addr in collected:
        print(addr)

if __name__ == "__main__":
    main()
"""


# -------------------------------------------------------------------
# SSH helpers
# -------------------------------------------------------------------
def ssh_check(ip: str, user: str, pwd: str) -> Tuple[bool, str]:
    """Teste simples de conexão SSH, com mensagem resumida."""
    try:
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        c.connect(
            ip,
            username=user,
            password=pwd,
            timeout=20,
            look_for_keys=False,
        )
        _, stdout, stderr = c.exec_command("hostnamectl --static || hostname")
        out = (stdout.read() or b"").decode("utf-8", "ignore").strip()
        err = (stderr.read() or b"").decode("utf-8", "ignore").strip()
        c.close()
        if err and not out:
            return False, "Falha ao obter hostname"
        return True, out or "Conectado"
    except (paramiko.ssh_exception.SSHException, OSError, socket.error, socket.timeout):
        return False, "Erro de conexão SSH"
    except Exception as e:
        msg = str(e)
        if "Authentication failed" in msg:
            return False, "Usuário/senha incorretos"
        if "timed out" in msg:
            return False, "Tempo esgotado"
        return False, "Erro de conexão"


def ssh_collect_mail_log_invalids(
    ip: str,
    user: str,
    pwd: str,
    timeout: int = 60,
) -> Tuple[bool, List[str], str]:
    """Envia o script, executa e devolve lista de e-mails."""
    ssh_user = (user or "").strip() or "root"
    needs_sudo = ssh_user.lower() != "root"

    try:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            ip,
            username=ssh_user,
            password=pwd,
            timeout=timeout,
            look_for_keys=False,
        )

        sftp = client.open_sftp()
        try:
            with sftp.file("/tmp/mail_log_invalids.py", "w") as f:
                f.write(MAIL_LOG_SCRIPT)
            sftp.chmod("/tmp/mail_log_invalids.py", 0o755)
        finally:
            sftp.close()

        cmd = "/tmp/mail_log_invalids.py"
        if needs_sudo:
            cmd = f"sudo -n {cmd}"

        stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
        out_lines = stdout.read().decode("utf-8", "ignore").splitlines()
        err = stderr.read().decode("utf-8", "ignore")
        exit_status = stdout.channel.recv_exit_status()
        client.close()

        invalids = [ln.strip() for ln in out_lines if ln.strip()]
        msg_err = err.strip()

        if exit_status != 0:
            if "Permission denied" in msg_err:
                return False, invalids, "Sem permissão para ler mail.log"
            if "No such file" in msg_err:
                return False, invalids, "mail.log não encontrado"
            if "python3" in msg_err and "not found" in msg_err:
                return False, invalids, "python3 não encontrado"
            return False, invalids, "Erro ao executar coleta"

        if invalids:
            return True, invalids, f"{len(invalids)} inválidos encontrados"
        return True, [], "Nenhum inválido neste ciclo"

    except (paramiko.ssh_exception.SSHException, OSError, socket.error, socket.timeout):
        return False, [], "Erro de conexão SSH"
    except Exception as e:
        msg = str(e)
        if "Authentication failed" in msg:
            return False, [], "Usuário/senha incorretos"
        if "timed out" in msg:
            return False, [], "Tempo esgotado"
        return False, [], "Erro na coleta"


# -------------------------------------------------------------------
# Worker por VPS
# -------------------------------------------------------------------
class VPSWorker(threading.Thread):
    def __init__(self, ip: str, user: str, pwd: str,
                 stop_event: threading.Event, intervalo: int = INTERVALO_PADRAO):
        super().__init__(daemon=True)
        self.ip = ip
        self.user = user
        self.pwd = pwd
        self.stop_event = stop_event
        self.intervalo = max(5, int(intervalo))
        self.total_invalids = 0
        self.errors = 0

    def run(self):
        LOGGER.add(f"[COLETA] Iniciando VPS {self.ip}")
        try:
            while not self.stop_event.is_set():
                ok, invalids, msg = ssh_collect_mail_log_invalids(
                    self.ip, self.user, self.pwd, timeout=60
                )

                if not ok:
                    self.errors += 1
                    LOGGER.add(f"[COLETA] {self.ip}: {msg}")
                else:
                    for rcpt in invalids:
                        if not is_valid_email_simple(rcpt):
                            continue
                        atomic_append_line(INVALIDOS_FILE, rcpt)
                        self.total_invalids += 1
                        with BOUNCES_LOCK:
                            global TOTAL_BOUNCES
                            TOTAL_BOUNCES += 1
                        LOGGER.add(f"[BOUNCE] {rcpt} ({self.ip})")

                    LOGGER.add(f"[COLETA] {self.ip}: {msg}")

                # espera fracionado pra responder rápido ao "Parar"
                for _ in range(self.intervalo):
                    if self.stop_event.is_set():
                        break
                    time.sleep(1.0)
        finally:
            LOGGER.add(
                f"[COLETA] Finalizado VPS {self.ip} "
                f"(inválidos={self.total_invalids}, erros={self.errors})"
            )


# -------------------------------------------------------------------
# GUI (CustomTkinter) estilo aba Provisionar
# -------------------------------------------------------------------
class MiniMailLogApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title("Coletor Bounce(VPS) - Caveira")
        self.geometry("620x460")
        self.minsize(480, 620)

        # ícone opcional (para Windows / PyInstaller)
        try:
            self.iconbitmap("icon.ico")
        except Exception:
            pass

        self._stop_event = threading.Event()
        self._workers: List[VPSWorker] = []
        self._running = False

        self.lbl_bounces = None
        self.ent_user = None
        self.cmb_interval = None

        ensure_files()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")
        self._build_ui()
        self._poll_log()

    def _build_ui(self):
        root = ctk.CTkFrame(self)
        root.pack(fill="both", expand=True, padx=10, pady=10)

        # Linha de título + contador de bounces
        top_row = ctk.CTkFrame(root)
        top_row.pack(fill="x", pady=(0, 6))

        lbl = ctk.CTkLabel(
            top_row,
            text="VPS — ip;senha (uma por linha) · Usuário SSH comum",
            anchor="w",
        )
        lbl.pack(side="left", fill="x", expand=True)

        self.lbl_bounces = ctk.CTkLabel(
            top_row,
            text="Bounces: 0",
            anchor="e",
        )
        self.lbl_bounces.pack(side="right")

        # Linha dividida ao meio: usuário SSH (esquerda) + intervalo (direita, combo)
        user_row = ctk.CTkFrame(root)
        user_row.pack(fill="x", pady=(0, 8))

        self.ent_user = ctk.CTkEntry(
            user_row,
            placeholder_text="root",
        )
        self.ent_user.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self.cmb_interval = ctk.CTkComboBox(
            user_row,
            values=INTERVALOS_FIXOS,
        )
        self.cmb_interval.set(str(INTERVALO_PADRAO))
        self.cmb_interval.pack(side="left", fill="x", expand=True, padx=(4, 0))

        # Caixa de VPS
        self.txt_vps = ctk.CTkTextbox(root, height=220)
        self.txt_vps.pack(fill="both", expand=True, pady=(0, 8))

        # Linha de botões
        btn_row = ctk.CTkFrame(root)
        btn_row.pack(fill="x", pady=(0, 6))

        self.btn_check = ctk.CTkButton(
            btn_row,
            text="Check VPS",
            command=self.on_check,
        )
        self.btn_check.pack(side="left", expand=True, fill="x", padx=(0, 4))

        self.btn_start = ctk.CTkButton(
            btn_row,
            text="Coletar bounces",
            command=self.on_start,
        )
        self.btn_start.pack(side="left", expand=True, fill="x", padx=4)

        self.btn_stop = ctk.CTkButton(
            btn_row,
            text="Parar",
            command=self.on_stop,
            state="disabled",
        )
        self.btn_stop.pack(side="left", expand=True, fill="x", padx=(4, 0))

        # Log fino inferior
        self.txt_log = ctk.CTkTextbox(root, height=80)
        self.txt_log.pack(fill="x", pady=(4, 0))
        self.txt_log.configure(state="disabled")

    # ---------------- helpers ----------------
    def _get_intervalo(self) -> int:
        """Lê o intervalo do combo (30, 60, 90, 120)."""
        val_str = (self.cmb_interval.get() or "").strip()
        if val_str not in INTERVALOS_FIXOS:
            val_str = str(INTERVALO_PADRAO)
            self.cmb_interval.set(val_str)
        try:
            return int(val_str)
        except ValueError:
            self.cmb_interval.set(str(INTERVALO_PADRAO))
            return INTERVALO_PADRAO

    def _parse_vps(self) -> List[Tuple[str, str, str]]:
        raw = self.txt_vps.get("1.0", "end")
        linhas = [
            ln.strip()
            for ln in raw.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]

        user_comum = self.ent_user.get().strip() or "root"
        vps_list: List[Tuple[str, str, str]] = []

        for ln in linhas:
            parts = [p.strip() for p in ln.split(";") if p.strip()]
            if len(parts) == 2:
                ip, pwd = parts
                user = user_comum
            elif len(parts) >= 3:
                ip, user, pwd = parts[0], parts[1], parts[2]
            else:
                continue
            if not ip or not pwd:
                continue
            vps_list.append((ip, user, pwd))

        return vps_list

    # ---------------- ações ----------------
    def on_check(self):
        vps_list = self._parse_vps()
        if not vps_list:
            LOGGER.add("[CHECK] Nenhuma VPS informada.")
            return

        LOGGER.add(f"[CHECK] Testando {len(vps_list)} VPS...")

        def checker(ip: str, user: str, pwd: str):
            ok, info = ssh_check(ip, user, pwd)
            if ok:
                LOGGER.add(f"[CHECK] {ip}: OK ({info})")
            else:
                LOGGER.add(f"[CHECK] {ip}: FALHA ({info})")

        for ip, user, pwd in vps_list:
            threading.Thread(
                target=checker,
                args=(ip, user, pwd),
                daemon=True,
            ).start()

    def on_start(self):
        if self._running:
            LOGGER.add("[COLETA] Já em execução.")
            return

        vps_list = self._parse_vps()
        if not vps_list:
            LOGGER.add("[COLETA] Informe ao menos uma VPS.")
            return

        intervalo = self._get_intervalo()

        self._stop_event.clear()
        self._workers = []

        for ip, user, pwd in vps_list:
            w = VPSWorker(ip, user, pwd, self._stop_event, intervalo=intervalo)
            self._workers.append(w)
            w.start()

        self._running = True
        self.btn_start.configure(state="disabled")
        self.btn_check.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        LOGGER.add(
            f"[COLETA] Iniciada com {len(self._workers)} VPS "
            f"(intervalo {intervalo}s)."
        )

    def on_stop(self):
        if not self._running:
            LOGGER.add("[COLETA] Nenhuma coleta em andamento.")
            return

        LOGGER.add("[COLETA] Solicitando parada...")
        self._stop_event.set()

        def joiner():
            for w in self._workers:
                w.join(timeout=5)
            self._running = False
            self.btn_start.configure(state="normal")
            self.btn_check.configure(state="normal")
            self.btn_stop.configure(state="disabled")
            LOGGER.add("[COLETA] Todas as VPS foram finalizadas.")

        threading.Thread(target=joiner, daemon=True).start()

    # ---------------- log / contador ----------------
    def _poll_log(self):
        linhas = LOGGER.drain()
        if linhas:
            self.txt_log.configure(state="normal")
            for ln in linhas:
                self.txt_log.insert("end", ln + "\n")
            self.txt_log.see("end")
            self.txt_log.yview_moveto(1.0)

            # limita tamanho do log (últimas 300 linhas)
            conteudo = self.txt_log.get("1.0", "end-1c")
            lines = conteudo.splitlines()
            if len(lines) > 300:
                novo = "\n".join(lines[-300:])
                self.txt_log.delete("1.0", "end")
                self.txt_log.insert("end", novo)
                self.txt_log.see("end")
                self.txt_log.yview_moveto(1.0)

            self.txt_log.configure(state="disabled")

        # atualiza contador de bounces
        with BOUNCES_LOCK:
            b = TOTAL_BOUNCES
        if self.lbl_bounces is not None:
            self.lbl_bounces.configure(text=f"Bounces: {b}")

        self.after(300, self._poll_log)


# -------------------------------------------------------------------
# main
# -------------------------------------------------------------------
def main():
    ensure_files()
    app = MiniMailLogApp()
    app.mainloop()


if __name__ == "__main__":
    main()
