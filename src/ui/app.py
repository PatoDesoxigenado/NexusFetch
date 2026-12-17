"""Janela principal do Nexus Fetch com fila de mensagens (Queue) 100% thread-safe."""
import os
import queue
import threading
from typing import Optional
import customtkinter as ctk
from PIL import Image

from src.config import (
    APP_NAME,
    APP_VERSION,
    WINDOW_WIDTH,
    WINDOW_HEIGHT,
    WINDOW_MIN_WIDTH,
    WINDOW_MIN_HEIGHT,
    MODULE_YOUTUBE,
    MODULE_CONVERTER,
    MODULE_COMPRESSOR,
    MODULE_MULTI_DOWNLOAD,
    MODULE_TRIMMER,
    ICON_ICO_PATH,
    ICON_PNG_PATH,
)
from src.ui.theme import Theme
from src.ui.components.navbar import NavBar
from src.ui.components.url_input import UrlInputBar
from src.ui.components.preview import MediaPreviewCard
from src.ui.components.format_bar import FormatSelectionBar
from src.ui.components.progress import DownloadActionSection
from src.ui.components.diag_modal import DiagnosticModal
from src.ui.components.converter_view import ConverterView
from src.ui.components.compressor_view import CompressorView
from src.ui.components.multi_download_view import MultiDownloadView
from src.ui.components.trimmer_view import TrimmerView

from src.utils.diagnostics import run_startup_diagnostics, DiagnosticResult
from src.core.metadata import extract_media_info, MediaMetadata, clear_thumbnail_cache
from src.core.downloader import MediaDownloader
from src.utils.logger import log_info, log_error
from src.utils.settings import get_setting
from src.utils.notifications import notify_async

class NexusFetchApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        saved_theme = get_setting("theme", "dark")
        ctk.set_appearance_mode(saved_theme)
        ctk.set_default_color_theme("dark-blue")

        self.title(f"{APP_NAME} v{APP_VERSION}")
        self.geometry(f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}")
        self.minsize(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT)
        self.configure(fg_color=Theme.BG_DARK)

        # Fila de comunicação Thread-Safe
        self.ui_queue = queue.Queue()
        self._poll_ui_queue()

        # Ícone da Janela
        self._set_window_icon()

        # Estado da Aplicação
        self.active_module = MODULE_YOUTUBE
        self.current_metadata: Optional[MediaMetadata] = None
        self.downloader = MediaDownloader()
        self.diag_result: Optional[DiagnosticResult] = None

        # Construção da Interface
        self._build_ui()
        self._setup_global_shortcuts()

        # Executa a rotina de diagnóstico de inicialização
        self.after(200, self._perform_startup_check)
        self.after(500, self._start_background_update_checks)

    def _setup_global_shortcuts(self):
        """Configura atalhos de teclado globais para usuários frequentes (Regra 2 de Shneiderman)."""
        self.bind_all("<Control-Key-1>", lambda e: self.navbar.select_tab_by_index(0))
        self.bind_all("<Control-Key-2>", lambda e: self.navbar.select_tab_by_index(1))
        self.bind_all("<Control-Key-3>", lambda e: self.navbar.select_tab_by_index(2))
        self.bind_all("<Control-Key-4>", lambda e: self.navbar.select_tab_by_index(3))

        self.bind_all("<Control-v>", self._handle_global_paste)
        self.bind_all("<Control-V>", self._handle_global_paste)
        self.bind_all("<Escape>", self._handle_global_escape)

    def _handle_global_paste(self, event=None):
        if self.active_module not in (MODULE_CONVERTER, MODULE_COMPRESSOR, MODULE_MULTI_DOWNLOAD):
            try:
                self.url_bar.entry_url.focus_set()
            except Exception:
                pass

    def _handle_global_escape(self, event=None):
        if self.active_module == MODULE_CONVERTER:
            if getattr(self.converter_view, "is_converting", False):
                self.converter_view._cancel_conversion()
        elif self.active_module == MODULE_COMPRESSOR:
            if getattr(self.compressor_view, "is_compressing", False):
                self.compressor_view._cancel_compression()
        elif self.active_module == MODULE_MULTI_DOWNLOAD:
            if getattr(self.multi_download_view, "is_downloading", False):
                self.multi_download_view._cancel_download()
        else:
            if getattr(self.downloader, "is_downloading", False):
                self._cancel_download()
            else:
                self.url_bar.clear_feedback()

    def run_on_ui(self, func, *args):
        """Agrega chamadas à fila thread-safe para execução na thread principal do Tkinter."""
        self.ui_queue.put((func, args))

    def _poll_ui_queue(self):
        """Processa todas as mensagens pendentes na thread do Tkinter sem bloquear."""
        try:
            while True:
                func, args = self.ui_queue.get_nowait()
                try:
                    func(*args)
                except Exception as e:
                    log_error(f"Erro ao executar callback na UI: {e}")
        except queue.Empty:
            pass
        self.after(40, self._poll_ui_queue)

    def _set_window_icon(self):
        try:
            if os.path.exists(ICON_ICO_PATH):
                self.iconbitmap(ICON_ICO_PATH)
            elif os.path.exists(ICON_PNG_PATH):
                icon_img = Image.open(ICON_PNG_PATH)
                from PIL import ImageTk
                tk_icon = ImageTk.PhotoImage(icon_img)
                self.wm_iconphoto(True, tk_icon)
        except Exception:
            pass

    def _build_ui(self):
        self.main_container = ctk.CTkFrame(self, fg_color="transparent")
        self.main_container.pack(fill="both", expand=True, padx=24, pady=18)

        # 1. Topo: Barra de Navegação (Fixa no topo)
        self.navbar = NavBar(
            self.main_container,
            on_module_selected=self._on_module_changed
        )
        self.navbar.pack(side="top", fill="x", pady=(0, 12))

        # 2. Rodapé: Barra de Progresso e Botão BAIXAR (Ancorada permanentemente)
        self.action_section = DownloadActionSection(
            self.main_container,
            on_start_download=self._start_download,
            on_cancel_download=self._cancel_download
        )
        self.action_section.pack(side="bottom", fill="x", pady=(12, 0))

        # 3. Centro: Container Principal com rolagem suave
        self.scroll_area = ctk.CTkScrollableFrame(
            self.main_container,
            fg_color="transparent",
            scrollbar_button_color=Theme.SECONDARY,
            scrollbar_button_hover_color=Theme.SECONDARY_HOVER
        )
        self.scroll_area.pack(side="top", fill="both", expand=True)

        # 3.1 Campo de Entrada de URL
        self.url_bar = UrlInputBar(
            self.scroll_area,
            on_analyze=self._on_analyze_url,
            on_cross_redirect=self._on_cross_redirect
        )
        self.url_bar.pack(fill="x", pady=(0, 10))

        # 3.2 Card de Boas-vindas (Exibido no estado inicial colado à barra de URL)
        self.welcome_card = ctk.CTkFrame(
            self.scroll_area,
            fg_color=Theme.BG_CARD,
            corner_radius=Theme.CORNER_RADIUS,
            border_width=1,
            border_color=Theme.BORDER
        )
        self.welcome_card.pack(fill="x", pady=(0, 10))

        w_content = ctk.CTkFrame(self.welcome_card, fg_color="transparent")
        w_content.pack(fill="x", padx=20, pady=20)

        ctk.CTkLabel(
            w_content,
            text="Pronto para Baixar suas Mídias",
            font=Theme.FONT_SUBTITLE,
            text_color=Theme.TEXT_MAIN
        ).pack(anchor="w", pady=(0, 4))

        ctk.CTkLabel(
            w_content,
            text="Cole o link do YouTube, Twitter/X ou Instagram acima e clique em 'Analisar' para ver a prévia e opções de download.",
            font=Theme.FONT_BODY,
            text_color=Theme.TEXT_NORMAL
        ).pack(anchor="w", pady=(0, 12))

        pills_row = ctk.CTkFrame(w_content, fg_color="transparent")
        pills_row.pack(anchor="w")

        self._add_badge(pills_row, "▶ YouTube (Vídeos até 4K e Áudio MP3 320kbps)")
        self._add_badge(pills_row, "📸 Instagram (Reels e Fotos)")
        self._add_badge(pills_row, "✖ Twitter / X (Vídeos, GIFs e Fotos HD)")

        # 3.3 Card de Preview da Mídia (Oculto inicialmente até analisar o primeiro link)
        self.preview_card = MediaPreviewCard(
            self.scroll_area,
            on_status_message=self._show_temp_status,
            on_selection_changed=self._on_playlist_selection_changed,
            app_instance=self
        )

        # 3.4 Barra de Seleção de Formato e Pasta (Oculta inicialmente até analisar o primeiro link)
        self.format_bar = FormatSelectionBar(
            self.scroll_area,
            on_options_changed=self._on_format_options_changed
        )

        # 3.5 Visão do Conversor de Mídia (Inicialmente oculta)
        self.converter_view = ConverterView(
            self.scroll_area,
            app_instance=self
        )

        # 3.6 Visão do Compressor Discord / WhatsApp (Inicialmente oculta)
        self.compressor_view = CompressorView(
            self.scroll_area,
            app_instance=self
        )

        # 3.7 Visão de Multi-Download / Fila de Links (Inicialmente oculta)
        self.multi_download_view = MultiDownloadView(
            self.scroll_area,
            app_instance=self
        )

        # 3.8 Visão de Recorte Rápido / Trim & Clip (Inicialmente oculta)
        self.trimmer_view = TrimmerView(
            self.scroll_area,
            app_instance=self
        )

    def _add_badge(self, parent, text: str):
        badge = ctk.CTkFrame(
            parent,
            fg_color=Theme.BG_CARD_LIGHT,
            corner_radius=Theme.CORNER_RADIUS_SM,
            border_width=1,
            border_color=Theme.BORDER_SUBTLE
        )
        badge.pack(side="left", padx=(0, 8), pady=2)
        ctk.CTkLabel(
            badge,
            text=text,
            font=Theme.FONT_SMALL_BOLD,
            text_color=Theme.TEXT_NORMAL
        ).pack(padx=10, pady=4)

    def _perform_startup_check(self):
        """Executa a checagem das bibliotecas e ambiente ao abrir o app."""
        self.diag_result = run_startup_diagnostics()
        if not self.diag_result.ffmpeg_available or not self.diag_result.write_permission:
            DiagnosticModal(self, self.diag_result)

    def _start_background_update_checks(self):
        """Inicia verificação em segundo plano do motor yt-dlp e de novas versões do aplicativo."""
        # 1. Thread de atualização do motor yt-dlp + runtime JS (Deno) para PCs limpos
        def ytdlp_worker():
            try:
                from src.utils.updater import check_and_update_ytdlp
                from src.utils.diagnostics import (
                    find_js_runtime,
                    install_deno_auto,
                    find_ffmpeg_detailed,
                    install_ffmpeg_auto,
                )
                def on_status(msg):
                    self.run_on_ui(self.url_bar.set_system_busy, True, msg)

                updated, message = check_and_update_ytdlp(on_status=on_status)

                has_js, _, _ = find_js_runtime()
                deno_installed = False
                deno_msg = ""
                if not has_js:
                    deno_installed, deno_msg = install_deno_auto(
                        on_progress=lambda _pct, msg: on_status(msg)
                    )

                ffmpeg_upgraded = False
                ffmpeg_msg = ""
                ff_ok, ff_path, _ff_ver, ff_compat, ff_reason = find_ffmpeg_detailed()
                if ff_ok and not ff_compat:
                    log_info(
                        f"FFmpeg incompatível detectado ({ff_path}: {ff_reason}). "
                        f"Instalando versão estável (GnuTLS) em ~/.nexusfetch/bin..."
                    )
                    ffmpeg_upgraded, ffmpeg_msg = install_ffmpeg_auto(
                        on_progress=lambda _pct, msg: on_status(msg)
                    )

                if updated or deno_installed or ffmpeg_upgraded:
                    final_msg = message if updated else (deno_msg if deno_installed else ffmpeg_msg)
                    def notify_done():
                        self.url_bar.set_system_busy(False)
                        self.url_bar.show_info(final_msg)
                        self.after(4500, self.url_bar.clear_feedback)
                    self.run_on_ui(notify_done)
                else:
                    self.run_on_ui(self.url_bar.set_system_busy, False)
            except Exception as e:
                log_error(f"Erro ao verificar atualização do yt-dlp: {e}")
                self.run_on_ui(self.url_bar.set_system_busy, False)

        threading.Thread(target=ytdlp_worker, daemon=True).start()

        # 2. Thread de atualização do aplicativo (dist)
        def app_worker():
            try:
                from src.utils.updater import check_app_update, download_app_update, is_update_ready

                if is_update_ready():
                    def notify_ready():
                        self.navbar.show_update_button(
                            text="⚡ Reiniciar e Atualizar",
                            command=self._trigger_in_app_update,
                            fg_color="#059669"
                        )
                    self.run_on_ui(notify_ready)
                    return

                update_info = check_app_update()
                if update_info:
                    log_info(f"Nova versão do NexusFetch detectada: {update_info['sha'][:7]}")

                    def notify_downloading():
                        self.navbar.show_update_button(
                            text="⚡ Baixando Nova Versão...",
                            fg_color="#D97706",
                            state="disabled"
                        )
                    self.run_on_ui(notify_downloading)

                    success = download_app_update(update_info)
                    if success:
                        def notify_ready_to_restart():
                            self.navbar.show_update_button(
                                text="⚡ Reiniciar e Atualizar",
                                command=self._trigger_in_app_update,
                                fg_color="#059669"
                            )
                        self.run_on_ui(notify_ready_to_restart)
                    else:
                        self.run_on_ui(self.navbar.hide_update_button)

            except Exception as e:
                log_error(f"Erro ao verificar atualização do app: {e}")

        threading.Thread(target=app_worker, daemon=True).start()

    def _trigger_in_app_update(self):
        """
        Mantém a janela do NexusFetch aberta durante a instalação da atualização,
        exibe a confirmação com o caminho do novo executável e só então fecha o antigo
        e abre o novo automaticamente.
        """
        from src.utils.updater import apply_app_update_and_restart

        self.navbar.show_update_button(
            text="⏳ Instalando...",
            fg_color="#D97706",
            state="disabled",
        )

        def on_update_status(msg: str):
            def update_ui():
                self.url_bar.show_info(msg)
                self.action_section.set_status_message(msg)
                if msg.startswith("✓"):
                    self.navbar.show_update_button(
                        text="✓ Atualizado! Reiniciando...",
                        fg_color="#059669",
                        state="disabled",
                    )
                elif msg.startswith("✖"):
                    self.navbar.show_update_button(
                        text="⚡ Tentar Atualizar",
                        command=self._trigger_in_app_update,
                        fg_color="#DC2626",
                        state="normal",
                    )
            self.run_on_ui(update_ui)

        threading.Thread(
            target=apply_app_update_and_restart,
            kwargs={"on_status": on_update_status, "delay_before_exit": 1.0},
            daemon=True,
        ).start()

    def _on_module_changed(self, module_key: str):
        self.active_module = module_key
        # Oculta todas as views dedicadas primeiro
        self.converter_view.pack_forget()
        self.compressor_view.pack_forget()
        self.multi_download_view.pack_forget()
        self.trimmer_view.pack_forget()

        if module_key in (MODULE_CONVERTER, MODULE_COMPRESSOR, MODULE_MULTI_DOWNLOAD, MODULE_TRIMMER):
            # Oculta interface do Downloader principal
            self.url_bar.pack_forget()
            self.welcome_card.pack_forget()
            self.preview_card.pack_forget()
            self.format_bar.pack_forget()
            self.action_section.pack_forget()
            # Exibe a aba dedicada correspondente
            if module_key == MODULE_CONVERTER:
                self.converter_view.pack(fill="both", expand=True)
            elif module_key == MODULE_COMPRESSOR:
                self.compressor_view.pack(fill="both", expand=True)
            elif module_key == MODULE_MULTI_DOWNLOAD:
                self.multi_download_view.pack(fill="both", expand=True)
            else:
                self.trimmer_view.pack(fill="both", expand=True)
        else:
            # Restaura interface do Downloader
            self.action_section.pack(side="bottom", fill="x", pady=(12, 0))
            self.url_bar.pack(fill="x", pady=(0, 10))
            self.url_bar.set_current_module(module_key)
            if self.current_metadata and not self.current_metadata.error:
                self.preview_card.pack(fill="x", pady=(0, 10))
                self.format_bar.pack(fill="x", pady=(0, 10))
            else:
                self.welcome_card.pack(fill="x", pady=(0, 10))

    def _on_cross_redirect(self, target_module: str, url: str):
        """Muda para a aba correta e dispara a análise automaticamente."""
        self.navbar.set_active_module(target_module)
        self.active_module = target_module
        self.url_bar.set_current_module(target_module)
        self.url_bar.set_url(url)
        self._on_analyze_url(url)

    def _on_analyze_url(self, url: str):
        """Dispara a extração de metadados em thread separada com limpeza completa."""
        clear_thumbnail_cache()
        self.url_bar.set_loading(True)

        def worker():
            metadata = None
            try:
                metadata = extract_media_info(url)
            except Exception as e:
                log_error("Erro fatal ao extrair mídia", e)
                metadata = MediaMetadata(
                    url=url,
                    title="Erro ao processar link",
                    uploader="Desconhecido",
                    duration=0,
                    duration_str="--:--",
                    thumbnail_url=None,
                    error=f"Falha na extração de dados: {str(e)[:100]}"
                )
            finally:
                # 100% garantido na fila da thread principal
                self.run_on_ui(self._on_metadata_received, metadata)

        threading.Thread(target=worker, daemon=True).start()

    def _on_metadata_received(self, metadata: Optional[MediaMetadata]):
        self.url_bar.set_loading(False)

        if not metadata:
            self.url_bar.show_error("Não foi possível carregar os dados deste link.")
            return

        self.current_metadata = metadata

        if metadata.error:
            self.url_bar.show_error(metadata.error)
            return

        # Oculta o card de boas-vindas e exibe os cards reais da mídia
        if self.welcome_card.winfo_ismapped():
            self.welcome_card.pack_forget()

        if not self.preview_card.winfo_ismapped():
            self.preview_card.pack(fill="x", pady=(0, 10))

        if not self.format_bar.winfo_ismapped():
            self.format_bar.pack(fill="x", pady=(0, 4))

        # Atualiza prévia e opções
        self.preview_card.display_metadata(metadata)
        self.format_bar.configure_for_media(metadata)

        if metadata.is_playlist:
            sel_count = sum(1 for it in metadata.playlist_items if it.is_selected)
            is_carousel = metadata.media_type == "carousel"
            noun = "MÍDIA" if is_carousel else "VÍDEO"
            empty_msg = "Nenhuma mídia selecionada" if is_carousel else "Nenhum vídeo selecionado"
            btn_text = f"⚡ BAIXAR {sel_count} {noun}{'S' if sel_count != 1 else ''}"
            self.action_section.show_ready_state(custom_text=btn_text)
            if sel_count == 0:
                self.action_section.set_download_button_text(empty_msg, enabled=False)
        else:
            self.action_section.show_ready_state()

    def _on_playlist_selection_changed(self, selected_count: int, total_count: int):
        """Callback acionado sempre que um item da playlist ou carrossel for marcado ou desmarcado."""
        is_carousel = bool(self.current_metadata and self.current_metadata.media_type == "carousel")
        noun = "MÍDIA" if is_carousel else "VÍDEO"
        empty_msg = "Nenhuma mídia selecionada" if is_carousel else "Nenhum vídeo selecionado"
        if selected_count > 0:
            btn_text = f"⚡ BAIXAR {selected_count} {noun}{'S' if selected_count != 1 else ''}"
            self.action_section.set_download_button_text(btn_text, enabled=True)
        else:
            self.action_section.set_download_button_text(empty_msg, enabled=False)

    def _on_format_options_changed(self):
        pass

    def _start_download(self):
        if not self.current_metadata or not self.current_metadata.url:
            self.url_bar.show_error("Nenhuma mídia selecionada para download.")
            return

        mode, format_id, output_dir = self.format_bar.get_selected_options()

        self.action_section.set_downloading_state()

        def on_prog(percent, speed_str, eta_str, filename):
            self.run_on_ui(self.action_section.update_progress, percent, speed_str, eta_str, filename)

        def on_stat(msg):
            self.run_on_ui(self.action_section.set_status_message, msg)

        def on_done(success, msg, path):
            self.run_on_ui(self.action_section.set_completed_state, success, msg, path)
            if success:
                notify_async("Nexus Fetch — Download Concluído", msg)

        self.downloader.download_async(
            url=self.current_metadata.url,
            output_dir=output_dir,
            mode=mode,
            format_id=format_id,
            media_type=self.current_metadata.media_type,
            image_urls=self.current_metadata.image_urls,
            title=self.current_metadata.title,
            playlist_items=self.current_metadata.playlist_items if self.current_metadata.is_playlist else None,
            on_progress=on_prog,
            on_status=on_stat,
            on_complete=on_done
        )

    def _cancel_download(self):
        self.downloader.cancel()
        self.action_section.set_status_message("Cancelando download...")

    def _show_temp_status(self, message: str, status_type: str = "info"):
        self.action_section.set_status_message(message)
