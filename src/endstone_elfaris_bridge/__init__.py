import asyncio
import json
import re
from collections import deque
from pathlib import Path

import aiohttp
import endstone.asyncio
from endstone.command import CommandSenderWrapper
from endstone.event import PlayerChatEvent, PlayerJoinEvent, PlayerQuitEvent, event_handler
from endstone.plugin import Plugin

_TEXT = 300
_PACKET = 8192
_CLEAN = re.compile(r"[\x00-\x1f\x7f]")


def clean(value, limit=_TEXT):
    return _CLEAN.sub("", value).strip()[:limit] if isinstance(value, str) else ""


class ElfarisBridgePlugin(Plugin):
    api_version = "0.11"
    prefix = "ElfarisBridge"
    description = "Ponte bidirecional Minecraft Bedrock ↔ Elfaris WhatsApp."
    authors = ["Elfaris"]

    def on_enable(self):
        self.save_default_config()
        cfg = self.config
        self.url = str(cfg.get("url", "")).strip()
        self.token_path = Path(str(self.data_folder)) / "bridge-token"
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.credential = self.token_path.read_text(encoding="utf-8").strip()
        except OSError:
            self.credential = str(cfg.get("pairing_code", "")).strip()
        self.closing = False
        self.queue = asyncio.Queue(maxsize=100)
        self.seen = deque(maxlen=512)
        self.loop = endstone.asyncio.get_loop()
        self.future = None
        self.autonomy_enabled = False
        self.companion_spawned = False
        self.autonomy_task = None
        if not self.url.startswith(("wss://", "ws://")) or len(self.credential) < 8:
            self.logger.error("Configure url e pairing_code no config.toml. Após parear, a credencial será salva automaticamente.")
            return
        self.register_events(self)
        self.autonomy_task = self.server.scheduler.run_task(self, self.publish_autonomy_state, delay=40, period=100)
        self.future = endstone.asyncio.submit(self.connection_loop())
        self.logger.info("Ponte ativada; iniciando pareamento/conexão com Elfaris.")

    def on_disable(self):
        self.closing = True
        if self.future:
            self.future.cancel()
        if self.autonomy_task:
            self.autonomy_task.cancel()
        self.logger.info("Ponte desativada.")

    def enqueue(self, packet):
        if self.closing:
            return
        def put():
            if not self.closing and not self.queue.full():
                self.queue.put_nowait(packet)
        self.loop.call_soon_threadsafe(put)

    async def sender(self, ws):
        while not self.closing and not ws.closed:
            try:
                await ws.send_json(await self.queue.get())
            except (aiohttp.ClientError, asyncio.TimeoutError):
                return

    async def connection_loop(self):
        delay = 2
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None)
        while not self.closing:
            sender = None
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.ws_connect(self.url, heartbeat=20, receive_timeout=45, max_msg_size=_PACKET) as ws:
                        await ws.send_json({"type": "minecraft.hello", "credential": self.credential})
                        delay = 2
                        self.server.scheduler.run_task(self, lambda: self.server.broadcast_message("§a[Elfaris] §fConectando à ponte WhatsApp..."))
                        sender = asyncio.create_task(self.sender(ws))
                        async for msg in ws:
                            if self.closing:
                                break
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                await self.handle_packet(msg.data)
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log_later(f"Conexão com Elfaris falhou: {type(exc).__name__}: {exc}")
            finally:
                if sender:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
            if not self.closing:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def handle_packet(self, raw):
        if len(raw.encode("utf-8", errors="replace")) > _PACKET:
            return
        try:
            packet = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(packet, dict):
            return
        kind = packet.get("type")
        if kind == "minecraft.authenticated":
            self.announce_capabilities()
            return
        if kind == "minecraft.paired":
            token = clean(packet.get("token"), 128)
            if len(token) >= 32:
                self.token_path.write_text(token, encoding="utf-8")
                try:
                    self.token_path.chmod(0o600)
                except OSError:
                    pass
                self.credential = token
                try:
                    self.config["pairing_code"] = ""
                    self.save_config()
                except Exception:
                    pass
                self.log_later("Pareamento concluído. Credencial permanente salva; próximas conexões serão automáticas.")
                self.announce_capabilities()
            return
        if kind == "minecraft.say":
            text = clean(packet.get("text"), 500)
            if text:
                speaker = clean(packet.get("speaker"), 32) or "Elfaris"
                self.server.scheduler.run_task(
                    self,
                    lambda: self.server.broadcast_message(f"§d[{speaker}] §f{text}") if not self.closing else None
                )
            return
        if kind == "minecraft.autonomy_control":
            self.autonomy_enabled = packet.get("enabled") is True
            if not self.autonomy_enabled:
                self.server.scheduler.run_task(self, self.remove_companion)
            return
        if kind == "minecraft.autonomy_action":
            action = clean(packet.get("action"), 16)
            target_name = clean(packet.get("targetPlayer"), 32)
            if action in ("follow", "stay", "greet", "retreat", "stop"):
                self.server.scheduler.run_task(
                    self,
                    lambda: self.apply_autonomy_action(action, target_name) if self.autonomy_enabled and not self.closing else None
                )
            return
        if kind == "minecraft.command":
            request_id = clean(packet.get("requestId"), 64)
            command = packet.get("command")
            if not request_id or not isinstance(command, str) or not command.strip():
                return
            if len(command) > 2048 or any(ord(char) < 32 or ord(char) == 127 for char in command):
                self.enqueue({
                    "type": "minecraft.command_result",
                    "requestId": request_id,
                    "success": False,
                    "output": "Comando inválido: limite de 2048 caracteres e sem caracteres de controle."
                })
                return
            command = command.strip().lstrip("/")
            self.server.scheduler.run_task(
                self,
                lambda: self.execute_command(request_id, command) if not self.closing else None
            )
            return
        if kind != "whatsapp.message":
            return
        mid = clean(packet.get("messageId"), 128)
        if mid:
            if mid in self.seen:
                return
            self.seen.append(mid)
        sender = clean(packet.get("sender"), 32) or "WhatsApp"
        text = clean(packet.get("text"))
        if text:
            line = f"§a[WhatsApp] §f{sender}§7: §r{text}"
            self.server.scheduler.run_task(self, lambda: self.server.broadcast_message(line) if not self.closing else None)

    def announce_capabilities(self):
        self.enqueue({
            "type": "minecraft.capabilities",
            "plugin_version": "1.4.0",
            "features": ["command", "autonomy"],
        })

    def protect_companion(self):
        if not self.companion_spawned:
            return
        # Verifica a presença sem guardar wrappers Actor nativos do Endstone.
        present, _ = self.run_internal_command('testfor @e[type=minecraft:allay,name="Elfaris",c=1]')
        if not present:
            self.companion_spawned = False
            return
        # Reaplica os efeitos periodicamente para evitar que expirem.
        self.run_internal_command('effect @e[type=minecraft:allay,name="Elfaris",c=1] resistance 999999 255 true')
        self.run_internal_command('effect @e[type=minecraft:allay,name="Elfaris",c=1] regeneration 999999 255 true')
        self.run_internal_command('effect @e[type=minecraft:allay,name="Elfaris",c=1] fire_resistance 999999 1 true')

    def publish_autonomy_state(self):
        if self.closing or not self.autonomy_enabled:
            return
        self.protect_companion()
        players = []
        try:
            for player in list(self.server.online_players)[:10]:
                location = player.location
                dimension = player.dimension
                players.append({
                    "name": clean(player.name, 32),
                    "x": float(location.x),
                    "y": float(location.y),
                    "z": float(location.z),
                    "dimension": str(getattr(dimension, "name", "unknown")),
                    "health": float(getattr(player, "health", 20)),
                })
            if players:
                self.enqueue({
                    "type": "minecraft.autonomy_state",
                    "companion_present": self.companion_spawned,
                    "companion": None,
                    "players": players,
                    "threats": [],
                })
        except Exception as exc:
            self.logger.warning(f"Falha ao observar jogadores para a IA: {type(exc).__name__}: {exc}")

    def run_internal_command(self, command):
        output = []
        errors = []
        def capture(message):
            value = str(message).strip()
            if value and len(output) < 10:
                output.append(value[:300])
        def capture_error(message):
            value = str(message).strip()
            if value and len(errors) < 10:
                errors.append(value[:300])
        try:
            sender = CommandSenderWrapper(self.server.command_sender, on_message=capture, on_error=capture_error)
            dispatched = bool(self.server.dispatch_command(sender, command))
            combined = "\\n".join(errors + output)
            failed_keys = ("commands.generic.syntax", "commands.generic.permission", "commands.generic.unknown", "commands.locate.structure.failure", "commands.testfor.failure", "commands.tp.failure", "commands.teleport.failure")
            failed = bool(errors) or any(key in combined for key in failed_keys)
            return dispatched and not failed, combined
        except Exception as exc:
            self.logger.warning(f"Falha em ação interna da companheira: {type(exc).__name__}: {exc}")
            return False, str(exc)

    def remove_companion(self):
        # Não guardar nem consultar wrappers Actor do C++: eles podem ficar inválidos entre ticks.
        self.run_internal_command('kill @e[type=minecraft:allay,name="Elfaris"]')
        self.companion_spawned = False

    def apply_autonomy_action(self, action, target_name):
        if action == "stop":
            self.remove_companion()
            return
        target = next((player for player in self.server.online_players if player.name == target_name), None)
        if target is None:
            return
        if action == "greet":
            self.server.broadcast_message("§d[Elfaris] §fOi! Estou acompanhando vocês.")
            return
        if action == "stay":
            if not self.companion_spawned:
                location = target.location
                x, y, z = float(location.x), float(location.y), float(location.z)
                command = f'summon minecraft:allay {x + 1.5:.2f} {y:.2f} {z + 1.5:.2f} "" "Elfaris"'
                success, _ = self.run_internal_command(command)
                if success:
                    self.companion_spawned = True
            self.protect_companion()
            return

        location = target.location
        x, y, z = float(location.x), float(location.y), float(location.z)
        if not self.companion_spawned:
            command = f'summon minecraft:allay {x + 1.5:.2f} {y:.2f} {z + 1.5:.2f} "" "Elfaris"'
            success, _ = self.run_internal_command(command)
            if not success:
                self.logger.warning("O comando summon não conseguiu criar a companheira.")
                return
            self.companion_spawned = True
            self.protect_companion()
            self.server.broadcast_message("§d[Elfaris] §fEntrei no mundo para acompanhar vocês!")
            return

        # Movimento via comando do servidor. Nenhum objeto Actor é retido ou acessado pelo Python.
        offset = 2.0 if action == "follow" else 3.0
        direction = 1.0 if action == "follow" else -1.0
        destination = f"{x + offset * direction:.2f} {y:.2f} {z + offset * direction:.2f}"
        success, _ = self.run_internal_command(
            f'tp @e[type=minecraft:allay,name="Elfaris",c=1] {destination}'
        )
        if not success:
            self.logger.warning("Não foi possível mover a companheira; a presença será verificada novamente.")
            self.companion_spawned = False
        else:
            self.protect_companion()

    def execute_command(self, request_id, command):
        output = []
        errors = []
        def capture(message):
            value = str(message).strip()
            if value and len(output) < 40:
                output.append(value[:500])
        def capture_error(message):
            value = str(message).strip()
            if value and len(errors) < 40:
                errors.append(value[:500])
        try:
            sender = CommandSenderWrapper(self.server.command_sender, on_message=capture, on_error=capture_error)
            dispatched = bool(self.server.dispatch_command(sender, command))
            result = "\\n".join(errors + output)[:3500]
            failed_keys = ("commands.generic.syntax", "commands.generic.permission", "commands.generic.unknown", "commands.locate.structure.failure", "commands.tp.failure", "commands.teleport.failure")
            success = dispatched and not errors and not any(key in result for key in failed_keys)
            if not result:
                result = "Comando aceito pelo servidor." if success else "Comando não encontrado ou recusado pelo servidor."
            translations = {
                "commands.locate.structure.success": "Estrutura localizada com sucesso. O servidor confirmou a localização; consulte também a mensagem de coordenadas enviada pelo próprio Minecraft.",
                "commands.locate.structure.failure": "Não foi possível localizar essa estrutura nesta dimensão.",
                "commands.generic.syntax": "Sintaxe inválida para esse comando.",
                "commands.generic.permission": "O servidor não permitiu executar esse comando.",
            }
            for key, translated in translations.items():
                if key in result:
                    result = translated
                    break
            chat_result = ("§a[Elfaris] §f" if success else "§c[Elfaris] §f") + result[:900]
            try:
                self.server.broadcast_message(chat_result)
            except Exception as chat_error:
                self.logger.warning(f"Não foi possível publicar o resultado no chat Minecraft: {type(chat_error).__name__}: {chat_error}")
            self.enqueue({"type": "minecraft.command_result", "requestId": request_id, "success": success, "output": result})
            self.logger.info(f"Comando remoto executado: {command[:160]} | sucesso={success} | resposta={result[:300]}")
        except Exception as exc:
            self.enqueue({"type": "minecraft.command_result", "requestId": request_id, "success": False, "output": f"Falha ao executar o comando: {type(exc).__name__}: {exc}"[:3500]})
            self.logger.error(f"Falha no comando remoto: {type(exc).__name__}: {exc}")

    def log_later(self, message):
        if not self.closing:
            self.server.scheduler.run_task(self, lambda: self.logger.warning(message) if not self.closing else None)

    @event_handler
    def on_chat(self, event: PlayerChatEvent):
        if not event.is_cancelled:
            text = clean(event.message)
            if text:
                self.enqueue({
                    "type": "minecraft.chat",
                    "player": clean(event.player.name, 32),
                    "text": text,
                    "isOperator": bool(getattr(event.player, "is_op", False)),
                })

    @event_handler
    def on_join(self, event: PlayerJoinEvent):
        self.enqueue({"type": "minecraft.join", "player": clean(event.player.name, 32)})

    @event_handler
    def on_quit(self, event: PlayerQuitEvent):
        self.enqueue({"type": "minecraft.leave", "player": clean(event.player.name, 32)})
