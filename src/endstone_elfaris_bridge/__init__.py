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
from endstone.level import Location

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
        self.companion = None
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
            "plugin_version": "1.3.0",
            "features": ["command", "autonomy"],
        })

    def publish_autonomy_state(self):
        if self.closing or not self.autonomy_enabled:
            return
        players = []
        threats = []
        try:
            online = list(self.server.online_players)
            for player in online[:10]:
                location = player.location
                dimension = player.dimension
                dimension_name = str(getattr(dimension, "name", "unknown"))
                players.append({
                    "name": clean(player.name, 32),
                    "x": float(location.x),
                    "y": float(location.y),
                    "z": float(location.z),
                    "dimension": dimension_name,
                    "health": float(getattr(player, "health", 20)),
                })
                hostile = ("zombie", "skeleton", "creeper", "spider", "witch", "pillager", "ravager", "phantom", "blaze", "ghast", "warden", "drowned", "husk", "slime", "magma_cube")
                for actor in list(getattr(dimension, "actors", []))[:250]:
                    actor_type = clean(str(getattr(actor, "type", "")), 64).lower()
                    if not any(name in actor_type for name in hostile):
                        continue
                    actor_location = actor.location
                    distance = ((actor_location.x - location.x) ** 2 + (actor_location.y - location.y) ** 2 + (actor_location.z - location.z) ** 2) ** 0.5
                    if distance <= 16:
                        threats.append({
                            "type": actor_type,
                            "distance": round(distance, 1),
                            "x": round(float(actor_location.x), 1),
                            "y": round(float(actor_location.y), 1),
                            "z": round(float(actor_location.z), 1),
                            "player": clean(player.name, 32),
                        })
            if players:
                companion_state = None
                if self.companion is not None and getattr(self.companion, "is_valid", False):
                    companion_location = self.companion.location
                    companion_state = {
                        "x": float(companion_location.x),
                        "y": float(companion_location.y),
                        "z": float(companion_location.z),
                        "dimension": str(getattr(self.companion.dimension, "name", "unknown")),
                    }
                self.enqueue({
                    "type": "minecraft.autonomy_state",
                    "companion_present": companion_state is not None,
                    "companion": companion_state,
                    "players": players,
                    "threats": threats[:20],
                })
        except Exception as exc:
            self.logger.warning(f"Falha ao observar o mundo para a IA: {type(exc).__name__}: {exc}")

    def find_companion(self, dimension):
        if self.companion is not None and getattr(self.companion, "is_valid", False):
            return self.companion
        try:
            for actor in list(getattr(dimension, "actors", [])):
                if getattr(actor, "name_tag", "") == "Elfaris" and "allay" in str(getattr(actor, "type", "")).lower():
                    self.companion = actor
                    return actor
        except Exception:
            pass
        self.companion = None
        return None

    def remove_companion(self):
        companion = self.companion
        self.companion = None
        if companion is None:
            try:
                for player in self.server.online_players:
                    companion = self.find_companion(player.dimension)
                    if companion is not None:
                        break
            except Exception:
                companion = None
        if companion is not None:
            try:
                if getattr(companion, "is_valid", False):
                    companion.remove()
            except Exception as exc:
                self.logger.warning(f"Não foi possível remover a companheira: {type(exc).__name__}: {exc}")

    def apply_autonomy_action(self, action, target_name):
        if action == "stop":
            self.remove_companion()
            return
        target = next((player for player in self.server.online_players if player.name == target_name), None)
        if target is None:
            return
        target_location = target.location
        dimension = target.dimension
        companion = self.find_companion(dimension)
        if action == "greet":
            self.server.broadcast_message("§d[Elfaris] §fOi! Estou acompanhando vocês.")
            return
        if action == "stay":
            return
        if companion is None:
            spawn_location = Location(
                dimension,
                float(target_location.x) + 1.5,
                float(target_location.y),
                float(target_location.z) + 1.5,
                float(getattr(target_location, "pitch", 0)),
                float(getattr(target_location, "yaw", 0)),
            )
            companion = dimension.spawn_actor(spawn_location, "minecraft:allay")
            if companion is None:
                self.logger.warning("Endstone não conseguiu criar a entidade companheira.")
                return
            companion.name_tag = "Elfaris"
            companion.is_name_tag_visible = True
            companion.is_name_tag_always_visible = True
            self.companion = companion
            self.server.broadcast_message("§d[Elfaris] §fEntrei no mundo para acompanhar vocês!")
            return
        current = companion.location
        distance = ((current.x - target_location.x) ** 2 + (current.y - target_location.y) ** 2 + (current.z - target_location.z) ** 2) ** 0.5
        if action == "retreat" or companion.dimension != dimension or distance > 7:
            offset = 2.0 if action == "follow" else 3.0
            destination = Location(
                dimension,
                float(target_location.x) + offset,
                float(target_location.y),
                float(target_location.z) + offset,
                float(getattr(target_location, "pitch", 0)),
                float(getattr(target_location, "yaw", 0)),
            )
            companion.teleport(destination)

    def execute_command(self, request_id, command):
        output = []
        def capture(message):
            value = str(message).strip()
            if value and len(output) < 40:
                output.append(value[:500])
        try:
            sender = CommandSenderWrapper(
                self.server.command_sender,
                on_message=capture,
                on_error=capture,
            )
            success = bool(self.server.dispatch_command(sender, command))
            result = "\n".join(output)[:3500]
            if not result:
                result = "Comando reconhecido e executado." if success else "Comando não encontrado ou não foi possível executá-lo."
            self.enqueue({
                "type": "minecraft.command_result",
                "requestId": request_id,
                "success": success,
                "output": result,
            })
            self.logger.info(f"Comando remoto executado: {command[:160]}")
        except Exception as exc:
            self.enqueue({
                "type": "minecraft.command_result",
                "requestId": request_id,
                "success": False,
                "output": f"Falha ao executar o comando: {type(exc).__name__}: {exc}"[:3500],
            })
            self.logger.error(f"Falha no comando remoto: {type(exc).__name__}: {exc}")

    def log_later(self, message):
        if not self.closing:
            self.server.scheduler.run_task(self, lambda: self.logger.warning(message) if not self.closing else None)

    @event_handler
    def on_chat(self, event: PlayerChatEvent):
        if not event.is_cancelled:
            text = clean(event.message)
            if text:
                self.enqueue({"type": "minecraft.chat", "player": clean(event.player.name, 32), "text": text})

    @event_handler
    def on_join(self, event: PlayerJoinEvent):
        self.enqueue({"type": "minecraft.join", "player": clean(event.player.name, 32)})

    @event_handler
    def on_quit(self, event: PlayerQuitEvent):
        self.enqueue({"type": "minecraft.leave", "player": clean(event.player.name, 32)})
