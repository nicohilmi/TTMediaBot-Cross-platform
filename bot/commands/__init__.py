from __future__ import annotations

import logging
import re
import threading
import time
from threading import Thread
from typing import Any, Dict, List, Optional, TYPE_CHECKING, Tuple

from bot import app_vars, errors
from bot.TeamTalk.structs import Message, User, UserType
from bot.commands import admin_commands, user_commands
from bot.commands.command import PENDING_ADS, PENDING_CANCEL_WORDS, PENDING_DLP, PENDING_TTL_SECONDS
from bot.commands.task_processor import TaskProcessor

re_command = re.compile("[a-z]+")
re_arg_split = re.compile(r"(?<!\\)\|")

if TYPE_CHECKING:
    from bot import Bot


class PendingRequest:
    """A command that waits for the next message of ONE user."""

    __slots__ = ("kind", "user_id", "created_at", "data")

    def __init__(self, kind: str, user_id: int, created_at: float, data: Optional[Dict[str, Any]] = None):
        self.kind = kind
        self.user_id = user_id
        self.created_at = created_at  # time.monotonic()
        self.data = data or {}


class CommandProcessor:
    def __init__(self, bot: Bot):
        self.task_processor = TaskProcessor(self)
        self.bot = bot
        self.config = bot.config
        self.config_manager = bot.config_manager
        self.cache = bot.cache
        self.cache_manager = bot.cache_manager
        self.module_manager = bot.module_manager
        self.player = bot.player
        self.service_manager = bot.service_manager
        self.ttclient = bot.ttclient
        self.translator = bot.translator
        self.locked = False
        # user id -> the follow-up that user was asked for; guarded by _pending_lock because
        # every message runs on a thread of its own.
        self._pending_lock = threading.Lock()
        self.pending_requests: Dict[int, PendingRequest] = {}
        self.download_links = {}
        self.adsc_enabled = False
        # Volatile search results state (reset on restart)
        self.search_results_count: int = 1
        self.pending_search_results: Dict[int, List] = {}
        self.commands_dict = {
            "h": user_commands.HelpCommand,
            "a": user_commands.AboutCommand,
            "p": user_commands.PlayPauseCommand,
            "u": user_commands.PlayUrlCommand,
            "sv": user_commands.ServiceCommand,
            "s": user_commands.StopCommand,
            "b": user_commands.PreviousTrackCommand,
            "n": user_commands.NextTrackCommand,
            "c": user_commands.SelectTrackCommand,
            "sb": user_commands.SeekBackCommand,
            "sf": user_commands.SeekForwardCommand,
            "v": user_commands.VolumeCommand,
            "sp": user_commands.SpeedCommand,
            "f": user_commands.FavoritesCommand,
            "m": user_commands.ModeCommand,
            "gl": user_commands.GetLinkCommand,
            "dl": user_commands.DownloadCommand,
            "dlv": user_commands.DownloadVideoCommand,
            "dlp": user_commands.DownloadPlaylistCommand,
            "r": user_commands.RecentsCommand,
            "jc": user_commands.JoinChannelCommand,
            # --- Fila de reprodução ---
            "qa": user_commands.QueueAddCommand,
            "ql": user_commands.QueueListCommand,
            "qr": user_commands.QueueRemoveCommand,
            "qc": user_commands.QueueClearCommand,
            "qs": user_commands.QueueSkipCommand,
            # --- Modo de resultados de busca ---
            "sr": user_commands.SearchResultsCommand,
            "sl": user_commands.SelectSearchResultCommand,
            "slc": user_commands.SearchResultsCountCommand,
            # --- Download por link ---
            "aad": user_commands.AddLinkCommand,
            "ad": user_commands.AddMultipleLinksCommand,
            "ads": user_commands.DownloadListCommand,
            "ld": user_commands.ListLinksCommand,
            "rd": user_commands.RemoveLinkCommand,
            "ldd": user_commands.DownloadDirectCommand,
            "adsc": user_commands.ToggleLocalDownloadCommand,
            # --- AI ---
            "ai": user_commands.AICommand,
            "chat": user_commands.ChatCommand,
        }
        self.admin_commands_dict = {
            "cg": admin_commands.ChangeGenderCommand,
            "cl": admin_commands.ChangeLanguageCommand,
            "cn": admin_commands.ChangeNicknameCommand,
            "cs": admin_commands.ChangeStatusCommand,
            "cc": admin_commands.ClearCacheCommand,
            "cm": admin_commands.ChannelMessagesCommand,
            "ajc": admin_commands.JoinChannelCommand,
            "bc": admin_commands.BlockCommandCommand,
            # "ts": TaskSchedulerCommand,
            "l": admin_commands.LockCommand,
            "ua": admin_commands.AdminUsersCommand,
            "ub": admin_commands.BannedUsersCommand,
            "eh": admin_commands.EventHandlingCommand,
            "sc": admin_commands.SaveConfigCommand,
            "va": admin_commands.VoiceTransmissionCommand,
            "rs": admin_commands.RestartCommand,
            "q": admin_commands.QuitCommand,
            "gcid": admin_commands.GetChannelIDCommand,
            "fo": admin_commands.FadeOutCommand,
            "install": admin_commands.InstallUpdateCommand,
        }

    def run(self):
        self.task_processor.start()

    def close(self) -> None:
        self.task_processor.close()
        close_playback = getattr(self.player, "close_playback_worker", None)
        if close_playback is not None:
            close_playback()

    def set_pending(
        self,
        user_id: int,
        kind: str,
        data: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> None:
        """Remember that the next message of ``user_id`` is the answer to command ``kind``."""
        created = time.monotonic() if now is None else now
        with self._pending_lock:
            self.pending_requests[user_id] = PendingRequest(kind, user_id, created, data)

    def take_pending(
        self, user_id: int, text: str, now: Optional[float] = None
    ) -> Optional[Tuple[PendingRequest, bool]]:
        """The pending request this message answers, as ``(request, cancelled)``, or None.

        None means the message is an ordinary one: nothing was pending, or the request had expired
        (it is dropped here, before the message is read as an argument). The request is removed
        either way, so it answers one message only.
        """
        current = time.monotonic() if now is None else now
        with self._pending_lock:
            request = self.pending_requests.get(user_id)
            if request is None:
                return None
            del self.pending_requests[user_id]
        if current - request.created_at > PENDING_TTL_SECONDS:
            logging.info(
                f"Pending '{request.kind}' request of user {user_id} expired "
                f"({current - request.created_at:.0f} s); the message is handled as a command"
            )
            return None
        return request, text.strip().lower() in PENDING_CANCEL_WORDS

    def __call__(self, message: Message) -> None:
        command_thread = Thread(target=self._run, args=(message,))
        command_thread.start()

    def _run(self, message: Message) -> None:
        try:
            chat_message = False
            pending = self.take_pending(message.user.id, message.text)
            if pending is not None and pending[1]:
                logging.info(f"Pending '{pending[0].kind}' request cancelled by user {message.user.username}")
                self.ttclient.send_message(self.translator.translate("Cancelled."), message.user)
                return
            if pending is not None:
                command_name = pending[0].kind
                arg = message.text
            elif self._is_chat_message(message.user):
                # Everything a user in a chat with the AI sends is for the AI.
                command_name = "chat"
                arg = message.text
                chat_message = True
            else:
                command_name, arg = self.parse_command(message.text)
            
            logging.info(f"Executing command '{command_name}' with args '{arg}' from user {message.user.username}")
            if self.check_access(message.user, command_name):
                if chat_message:
                    command_class = user_commands.AIChatMessageCommand
                else:
                    command_class = self.get_command(command_name, message.user)
                command = command_class(self)
                result = command(arg, message.user)
                if result:
                    response_started_at = time.perf_counter()
                    self.ttclient.send_message(
                        result,
                        message.user,
                    )
                    response_elapsed_ms = (
                        time.perf_counter() - response_started_at
                    ) * 1000
                    response_preview = str(result).replace("\n", "\\n")[:300]
                    logging.info(
                        "[PlaybackTiming] command_response_sent "
                        f"command={command_name} "
                        f"send_ms={response_elapsed_ms:.2f} "
                        f"response={response_preview!r}"
                    )
        except errors.InvalidArgumentError:
            self.ttclient.send_message(
                self.help(command_name, message.user),
                message.user,
            )
        except errors.AccessDeniedError as e:
            if str(e):
                logging.info(
                    f"Command '{command_name}' from user {message.user.username} "
                    f"was refused: {e}"
                )
            self.ttclient.send_message(str(e), message.user)
        except (errors.ParseCommandError, errors.UnknownCommandError):
            logging.info(
                f"Unknown command in message {message.text!r} "
                f"from user {message.user.username}"
            )
            self.ttclient.send_message(
                self.translator.translate('Unknown command. Send "h" for help.'),
                message.user,
            )
        except Exception as e:
            logging.error("", exc_info=True)
            self.ttclient.send_message(
                self.translator.translate("Error: {}").format(str(e)),
                message.user,
            )

    def _is_chat_message(self, user: User) -> bool:
        manager = self.bot.ai_manager
        if not manager.is_chatting(user):
            return False
        if user.channel.id != self.ttclient.channel.id:
            # Someone who left the bot's channel is no longer talking to the bot.
            manager.end_chat(user)
            return False
        return True

    def check_access(self, user: User, command: str) -> bool:
        if (
            not user.is_admin and user.type != UserType.Admin
        ) or app_vars.app_name in user.client_name:
            if app_vars.app_name in user.client_name:
                raise errors.AccessDeniedError("")
            elif user.is_banned:
                raise errors.AccessDeniedError(
                    self.translator.translate("You are banned"),
                )
            elif user.channel.id != self.ttclient.channel.id and command != "jc":
                raise errors.AccessDeniedError(
                    self.translator.translate("You are not in bot's channel"),
                )
            elif self.locked:
                raise errors.AccessDeniedError(
                    self.translator.translate("Bot is locked"),
                )
            elif command in self.config.general.blocked_commands:
                raise errors.AccessDeniedError(
                    self.translator.translate("This command is blocked"),
                )
            else:
                return True
        else:
            return True

    def get_command(self, command: str, user: User) -> Any:
        if command in self.commands_dict:
            return self.commands_dict[command]
        elif (
            user.is_admin or user.type == UserType.Admin
        ) and command in self.admin_commands_dict:
            return self.admin_commands_dict[command]
        else:
            raise errors.UnknownCommandError()

    def help(self, arg: str, user: User) -> str:
        if arg:
            if arg in self.commands_dict:
                return "{} {}".format(arg, self.commands_dict[arg](self).help)
            elif user.is_admin and arg in self.admin_commands_dict:
                return "{} {}".format(arg, self.admin_commands_dict[arg](self).help)
            else:
                return self.translator.translate("Unknown command")
        else:
            help_strings: List[str] = []
            for i in list(self.commands_dict):
                help_strings.append(self.help(i, user))
            if user.is_admin:
                for i in list(self.admin_commands_dict):
                    help_strings.append(self.help(i, user))
            return "\n".join(help_strings)

    def parse_command(self, text: str) -> Tuple[str, str]:
        text = text.strip()
        try:
            command = re.findall(re_command, text.split(" ")[0].lower())[0]
        except IndexError:
            raise errors.ParseCommandError()
        arg = " ".join(text.split(" ")[1::])
        return command, arg

    def split_arg(self, arg: str) -> List[str]:
        args = re.split(re_arg_split, arg)
        for i, arg in enumerate(args):
            args[i] = args[i].strip().replace("\\|", "|")
        return args
