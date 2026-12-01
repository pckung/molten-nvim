import hashlib
import json
import os
from typing import Any, Dict, List, Optional, Tuple
from itertools import chain

import pynvim
from pynvim.api import Buffer
from molten.code_cell import CodeCell
from molten.images import Canvas, get_canvas_given_provider, WeztermCanvas
from molten.info_window import create_info_window
from molten.ipynb import export_outputs, get_default_import_export_file, import_outputs
from molten.save_load import MoltenIOError, get_default_save_file, load, save
from molten.moltenbuffer import MoltenKernel
from molten.options import MoltenOptions
from molten.outputbuffer import OutputBuffer
from molten.outputchunks import (
    AnimationOutputChunk,
    ImageOutputChunk,
    OutputStatus,
    animation_frames_from_html,
    clean_up_text,
)
from molten.position import DynamicPosition, Position
from molten.runtime import get_available_kernels
from molten.jupyter_server_api import JupyterAPIManager, resolve_kernel_id
from molten.utils import MoltenException, notify_error, notify_info, notify_warn, nvimui
from pynvim import Nvim


@pynvim.plugin
class Molten:
    """The plugin class. Provides an interface for interacting with the plugin via vim functions,
    user commands and user autocommands.

    Invariants that must be maintained in order for this plugin to work:
    - Any CodeCell which belongs to some MoltenKernel _a_ never overlaps with any CodeCell which
      belongs to some MoltenKernel _b_.
    """

    nvim: Nvim
    canvas: Optional[Canvas]
    initialized: bool

    highlight_namespace: int
    extmark_namespace: int

    timer: Optional[int]
    input_timer: Optional[int]

    options: MoltenOptions

    # list of nvim buf numbers to a list of MoltenKernels 'attached' to that buffer
    buffers: Dict[int, List[MoltenKernel]]
    # list of kernel names to the MoltenKernel object that handles that kernel
    # duplicate names are sufixed with (n)
    molten_kernels: Dict[str, MoltenKernel]

    def __init__(self, nvim: Nvim):
        self.nvim = nvim
        self.initialized = False

        self.canvas = None
        self.buffers = {}
        self.timer = None
        self.input_timer = None
        self.molten_kernels = {}

    def _initialize(self) -> None:
        assert not self.initialized

        self.options = MoltenOptions(self.nvim)

        self.canvas = get_canvas_given_provider(self.nvim, self.options)
        self.canvas.init()

        self.highlight_namespace = self.nvim.funcs.nvim_create_namespace("molten-highlights")
        self.extmark_namespace = self.nvim.funcs.nvim_create_namespace("molten-extmarks")

        self.timer = self.nvim.eval(
            f"timer_start({self.options.tick_rate}, 'MoltenTick', {{'repeat': -1}})"
        )  # type: ignore

        self.input_timer = self.nvim.eval(
            f"timer_start({self.options.tick_rate}, 'MoltenTickInput', {{'repeat': -1}})"
        )  # type: ignore

        self._setup_highlights()
        self._set_autocommands()

        self.nvim.exec_lua("_prompt_init = require('prompt').prompt_init")
        self.nvim.exec_lua("_select_and_run = require('prompt').select_and_run")
        self.nvim.exec_lua("_prompt_init_and_run = require('prompt').prompt_init_and_run")

        self.initialized = True

    def _set_autocommands(self) -> None:
        self.nvim.command("augroup molten")
        self.nvim.command("autocmd CursorMoved  * call MoltenOnCursorMoved()")
        self.nvim.command("autocmd CursorMovedI * call MoltenOnCursorMoved()")
        self.nvim.command("autocmd WinScrolled  * call MoltenOnWinScrolled()")
        self.nvim.command("autocmd BufEnter     * call MoltenUpdateInterface()")
        self.nvim.command("autocmd BufLeave     * call MoltenBufLeave()")
        self.nvim.command("autocmd BufUnload    * call MoltenOnBufferUnload()")
        self.nvim.command("autocmd ExitPre      * call MoltenOnExitPre()")
        self.nvim.command("augroup END")

    def _setup_highlights(self) -> None:
        self.nvim.exec_lua("_hl_utils = require('hl_utils')")
        hl_utils = self.nvim.lua._hl_utils
        hl_utils.set_default_highlights(self.options.hl.defaults)

    def _deinitialize(self) -> None:
        for molten_kernels in self.buffers.values():
            for molten_kernel in molten_kernels:
                molten_kernel.deinit()
        if self.canvas is not None:
            self.canvas.deinit()
        if self.timer is not None:
            self.nvim.funcs.timer_stop(self.timer)
        if self.input_timer is not None:
            self.nvim.funcs.timer_stop(self.input_timer)

    def _initialize_if_necessary(self) -> None:
        if not self.initialized:
            self._initialize()

    def _get_current_buf_kernels(self, requires_instance: bool) -> Optional[List[MoltenKernel]]:
        self._initialize_if_necessary()

        maybe_molten = self.buffers.get(self.nvim.current.buffer.number)
        if requires_instance and (maybe_molten is None or len(maybe_molten) == 0):
            raise MoltenException(
                "Molten is not initialized in this buffer; run `:MoltenInit` to initialize."
            )
        return maybe_molten

    def _clear_on_buf_leave(self) -> None:
        if not self.initialized:
            return

        for molten_kernels in self.buffers.values():
            for molten_kernel in molten_kernels:
                molten_kernel.clear_interface()
                molten_kernel.clear_open_output_windows()

    def _clear_interface(
        self,
        molten_kernels: list[MoltenKernel] | None = None
    ) -> None:
        if not self.initialized:
            return

        if molten_kernels is not None:
            for molten_kernel in molten_kernels:
                molten_kernel.clear_virt_outputs()

        else:
            # NOTE: I think this is wrong, because it disables all available kernels, instead of just shutting down the one, that is being called to close.

            for molten_kernels in self.buffers.values():
                for molten_kernel in molten_kernels:
                    molten_kernel.clear_virt_outputs()

        self._clear_on_buf_leave()

    def _update_interface(self) -> None:
        """Called on load, show_output/hide_output and buf enter"""
        if not self.initialized:
            return

        molten_kernels = self._get_current_buf_kernels(False)
        if molten_kernels is None:
            return

        for m in molten_kernels:
            m.update_interface()

    def _on_cursor_moved(self, scrolled=False) -> None:
        if not self.initialized:
            return

        molten_kernels = self._get_current_buf_kernels(False)
        if molten_kernels is None:
            return

        for m in molten_kernels:
            m.on_cursor_moved(scrolled)

    @staticmethod
    def _server_kernel_id(kernel: MoltenKernel) -> Optional[str]:
        """id of the Jupyter Server kernel a molten kernel talks to (None for local kernels)"""
        manager = getattr(kernel.runtime, "kernel_manager", None)
        if isinstance(manager, JupyterAPIManager):
            return manager.kernel_id
        return None

    def _detach_buffer(self, buffer: Buffer) -> None:
        """Take this buffer off the kernel(s) it uses, leaving server kernels running: connecting
        a file to another kernel replaces its kernel instead of adding a second one (which made
        every run ask which kernel to use)."""
        kernels = list(self.buffers.get(buffer.number) or [])
        if not kernels:
            return
        what = ", ".join(
            k.kernel_id + (" (still running on the server)" if self._server_kernel_id(k)
                           else " (still used by other files)" if len(k.buffers) > 1 else " (stopped)")
            for k in kernels
        )
        self._clear_interface(kernels)
        for kernel in kernels:
            if len(kernel.buffers) > 1:  # other files still use it
                kernel.buffers = [b for b in kernel.buffers if b.number != buffer.number]
                continue
            manager = getattr(kernel.runtime, "kernel_manager", None)
            if isinstance(manager, JupyterAPIManager):
                manager._kernel_info["_keep"] = True  # don't shut it down on the server
            kernel.deinit()
            self.molten_kernels.pop(kernel.kernel_id, None)
        self.buffers.pop(buffer.number, None)
        notify_info(self.nvim, "Disconnected this file from " + what)

    def _initialize_buffer(self, kernel_name: str, shared=False) -> MoltenKernel | None:
        assert self.canvas is not None
        remote = kernel_name.startswith("http://") or kernel_name.startswith("https://")
        if remote and not shared:
            buffer = self.nvim.current.buffer
            target = resolve_kernel_id(kernel_name)
            if target:
                for kernel in self.buffers.get(buffer.number) or []:
                    if self._server_kernel_id(kernel) == target:
                        notify_info(self.nvim, f"Already connected to {kernel.kernel_id}")
                        return kernel
                for kernel in self.molten_kernels.values():
                    if self._server_kernel_id(kernel) == target:
                        # another file already talks to this kernel: share that connection
                        self._detach_buffer(buffer)
                        kernel.add_nvim_buffer(buffer)
                        self.buffers[buffer.number] = [kernel]
                        notify_info(self.nvim, f"Connected to {kernel.kernel_id} (shared with your other open files)")
                        return kernel
            self._detach_buffer(buffer)
        if shared:  # use an existing molten kernel, for a new neovim buffer
            molten = self.molten_kernels.get(kernel_name)
            if molten is not None:
                molten.add_nvim_buffer(self.nvim.current.buffer)
                self.buffers[self.nvim.current.buffer.number] = [molten]
                return molten

            notify_warn(
                self.nvim,
                f"No running kernel {kernel_name} to share. Continuing with a new kernel.",
            )

        kernel_id = kernel_name
        if self.molten_kernels.get(kernel_name) is not None:
            kernel_id = f"{kernel_name}_{len(self.molten_kernels)}"

        try:
            molten = MoltenKernel(
                self.nvim,
                self.canvas,
                self.highlight_namespace,
                self.extmark_namespace,
                self.nvim.current.buffer,
                self.options,
                kernel_name,
                kernel_id,
            )

            if remote:
                # a short name instead of the URL (which has the token in it, and & and % that
                # break commands): kernel spec name + the start of the server's kernel id
                manager = molten.runtime.kernel_manager
                spec = manager._kernel_info.get("name") or "remote"
                base = f"{spec}-{manager.kernel_id[:8]}"
                kernel_id, n = base, 1
                while kernel_id in self.molten_kernels:
                    n += 1
                    kernel_id = f"{base}-{n}"
                molten.kernel_id = kernel_id
                molten.runtime.kernel_id = kernel_id

            self.add_kernel(self.nvim.current.buffer, kernel_id, molten)
            molten._doautocmd("MoltenInitPost")
            if isinstance(self.canvas, WeztermCanvas):
                self.canvas.wezterm_split()

            return molten
        except Exception as e:
            notify_error(
                self.nvim, f"Could not initialize kernel named '{kernel_name}'.\nCaused By: {e}"
            )

    def add_kernel(self, buffer: Buffer, kernel_id: str, kernel: MoltenKernel):
        """Add a new MoltenKernel to be tracked by Molten.
        - Adds the new kernel to the buffer list for the given buffer
        - Adds the new kernel to the molten_kernels list, with a suffix if the name is already taken
        """
        if self.buffers.get(buffer.number) is None:
            self.buffers[buffer.number] = [kernel]
        else:
            self.buffers[buffer.number].append(kernel)

        self.molten_kernels[kernel_id] = kernel

    @pynvim.command("MoltenInit", nargs="*", sync=True, complete="file")  # type: ignore
    @nvimui  # type: ignore
    def command_init(self, args: List[str]) -> None:
        self._initialize_if_necessary()

        shared = False
        if len(args) > 0 and args[0] == "shared":
            shared = True
            args = args[1:]

        if len(args) > 0:
            kernel_name = args[0]
            self._initialize_buffer(kernel_name, shared=shared)
        else:
            PROMPT = "Select the kernel to launch:"
            available_kernels = [(x, False) for x in get_available_kernels()]
            running_kernels = [(x, True) for x in self.molten_kernels.keys()]

            if shared:
                # only show running kernels
                available_kernels = []

            kernels = available_kernels + running_kernels
            if len(kernels) == 0:
                notify_error(
                    self.nvim, f"Unable to find any {'shared' if shared else ''}kernels to launch."
                )
                return

            self.nvim.lua._prompt_init(kernels, PROMPT)

    @pynvim.function("MoltenInitUrl", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def function_init_url(self, args: List[str]) -> None:
        """Like `:MoltenInit <url>`, but the URL isn't subject to Ex-command expansion of % and #
        (which URL-encoded query strings are full of). Used by `molten.remote`."""
        self._initialize_if_necessary()
        self._initialize_buffer(args[0])

    def _deinit_buffer(self, molten_kernels: List[MoltenKernel]) -> None:
        # Have to copy this to get around reference issues
        for kernel in [x for x in molten_kernels]:
            kernel.deinit()
            for buf in kernel.buffers:
                self.buffers[buf.number].remove(kernel)
                if len(self.buffers[buf.number]) == 0:
                    del self.buffers[buf.number]
            del self.molten_kernels[kernel.kernel_id]

    def _do_evaluate_expr(self, kernel_name: str, expr):
        self._initialize_if_necessary()

        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None

        kernel = None
        for k in kernels:
            if k.kernel_id == kernel_name:
                kernel = k
                break
        if kernel is None:
            raise MoltenException(f"Kernel {kernel_name} not found")

        bufno = self.nvim.current.buffer.number
        cell = CodeCell(
            self.nvim,
            DynamicPosition(self.nvim, self.extmark_namespace, bufno, 0, 0),
            DynamicPosition(self.nvim, self.extmark_namespace, bufno, 0, 0, right_gravity=True),
        )

        kernel.run_code(expr, cell)

    def _get_sorted_buf_cells(self, kernels: List[MoltenKernel], bufnr: int) -> List[CodeCell]:
        return sorted([x for x in chain(*[k.outputs.keys() for k in kernels]) if x.bufno == bufnr])

    @pynvim.command("MoltenDeinit", nargs=0, sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_deinit(self) -> None:
        self._initialize_if_necessary()

        kernels = self._get_current_buf_kernels(True)

        # NOTE: Assert is generally a bad idea to use. Instead it is better to call custom error, or something like that.
        # Also, assert can be disabled with `-O` or `-OO` flags.
        # This is not a production solution
        assert kernels is not None  

        self._clear_interface(kernels)

        self._deinit_buffer(kernels)

    @pynvim.command("MoltenInfo", nargs=0, sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_info(self) -> None:
        create_info_window(self.nvim, self.molten_kernels, self.buffers, self.initialized)

    def _do_evaluate(self, kernel_name: str, pos: Tuple[Tuple[int, int], Tuple[int, int]]) -> None:
        self._initialize_if_necessary()

        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None

        kernel = None
        for k in kernels:
            if k.kernel_id == kernel_name:
                kernel = k
                break
        if kernel is None:
            raise MoltenException(f"Kernel {kernel_name} not found")

        bufno = self.nvim.current.buffer.number
        span = CodeCell(
            self.nvim,
            DynamicPosition(self.nvim, self.extmark_namespace, bufno, *pos[0]),
            DynamicPosition(self.nvim, self.extmark_namespace, bufno, *pos[1], right_gravity=True),
        )

        code = span.get_text(self.nvim)

        # delete overlapping cells from other kernels. Maintains the invariant that all code cells
        # from different kernels are disjoint
        for k in kernels:
            if k.kernel_id != kernel.kernel_id:
                if not k.try_delete_overlapping_cells(span):
                    return

        kernel.run_code(code, span)

    @pynvim.function("MoltenUpdateOption", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def function_update_option(self, args) -> None:
        self._initialize_if_necessary()

        if len(args) == 2:
            option, value = args
            self.options.update_option(option, value)
        else:
            notify_error(
                self.nvim,
                f"Wrong number of arguments passed to :MoltenUpdateOption, expected 2, given {len(args)}",
            )

    @pynvim.function("MoltenAvailableKernels", sync=True)  # type: ignore
    def function_available_kernels(self, _):
        """List of string kernel names that molten knows about"""
        return get_available_kernels()

    @pynvim.function("MoltenRunningKernels", sync=True)  # type: ignore
    def function_list_running_kernels(self, args: List[Optional[bool]]) -> List[str]:
        """List all the running kernels. When passed [True], returns only buf local kernels"""
        if not self.initialized:
            return []
        if len(args) > 0 and args[0]:
            buf = self.nvim.current.buffer.number
            if buf not in self.buffers:
                return []
            return [x.kernel_id for x in self.buffers[buf]]
        return list(self.molten_kernels.keys())

    @pynvim.function("MoltenStatusLineKernels", sync=True)  # type: ignore
    def function_status_line_kernels(self, args) -> str:
        kernels = self.function_list_running_kernels(args)
        return " ".join(kernels)

    @pynvim.function("MoltenStatusLineInit", sync=True)  # type: ignore
    def function_status_line_init(self, _) -> str:
        if self.initialized:
            return "Molten"
        return ""

    @pynvim.command("MoltenNext", sync=True, nargs="*")  # type: ignore
    @nvimui
    def command_next(self, args: List[str]) -> None:
        count = 1
        if len(args) > 0:
            try:
                count = int(args[0])
            except ValueError:
                count = 1

        c = self.nvim.api.win_get_cursor(0)
        bufnr = self.nvim.current.buffer.number
        pos = Position(bufnr, c[0] - 1, c[1])
        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None

        all_cells = self._get_sorted_buf_cells(kernels, bufnr)

        starting_index = None
        match all_cells:
            case [first, *_] if pos < first.begin:
                starting_index = 0
                if count > 0:
                    count -= 1
            case [*_, last] if last.end < pos:
                starting_index = len(all_cells) - 1
                if count < 0:
                    count += 1
            case _:
                for i, cell in enumerate(all_cells):
                    if pos in cell or (
                        i <= len(all_cells) - 2 and pos < all_cells[i + 1].begin and cell.end < pos
                    ):
                        starting_index = i

        if starting_index is not None:
            target_idx = (starting_index + count) % len(all_cells)
            target_pos = all_cells[target_idx].begin
            self.nvim.api.win_set_cursor(0, (target_pos.lineno + 1, target_pos.colno))
        else:
            notify_warn(self.nvim, "No cells to jump to")

    @pynvim.command("MoltenGoto", sync=True, nargs="*")  # type: ignore
    @nvimui
    def command_goto(self, args: List[str]) -> None:
        count = 1
        if len(args) > 0:
            try:
                count = int(args[0])
            except ValueError:
                count = 1

        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None

        all_cells = self._get_sorted_buf_cells(kernels, self.nvim.current.buffer.number)
        if len(all_cells) == 0:
            notify_warn(self.nvim, "No cells to jump to")
            return

        target_pos = all_cells[(count - 1) % len(all_cells)].begin
        self.nvim.api.win_set_cursor(0, (target_pos.lineno + 1, target_pos.colno))

    def _kernels_for_goto(self) -> List[MoltenKernel]:
        """this buffer's kernels first, then every other kernel (a kernel can run cells from
        several files)"""
        self._initialize_if_necessary()
        ordered: List[MoltenKernel] = list(self.buffers.get(self.nvim.current.buffer.number) or [])
        for kernel in self.molten_kernels.values():
            if kernel not in ordered:
                ordered.append(kernel)
        return ordered

    def _jump_to_cell(self, cell: CodeCell) -> bool:
        """Move the cursor to the cell's first line, in its file (switching to it if needed).
        <C-o> jumps back."""
        if not self.nvim.api.buf_is_valid(cell.bufno):
            return False
        target = None
        for win in self.nvim.api.tabpage_list_wins(0):
            if self.nvim.api.win_get_buf(win) == cell.bufno:
                target = win
                break
        self.nvim.command("normal! m'")  # so <C-o> comes back here
        if target is not None:
            self.nvim.api.set_current_win(target)
        else:
            self.nvim.command(f"buffer {cell.bufno}")
        line_count = self.nvim.api.buf_line_count(cell.bufno)
        line = min(cell.begin.lineno + 1, line_count)
        self.nvim.api.win_set_cursor(0, (line, 0))
        self.nvim.command("normal! zz")
        return True

    @pynvim.command("MoltenGotoRunning", sync=True, nargs=0)  # type: ignore
    @nvimui  # type: ignore
    def command_goto_running(self) -> None:
        """Jump to the cell that is running now (in any file). <C-o> jumps back."""
        kernels = self._kernels_for_goto()
        for kernel in kernels:
            # molten reads kernel messages only for the buffer you're in: catch up first, so
            # cells that finished while you were in another file don't count as running
            for _ in range(kernel.queued_outputs.qsize() + 2):
                kernel.tick()
            cell = kernel.running_cell()
            if cell is not None and self._jump_to_cell(cell):
                return
        last = self._last_run(kernels)
        if last is not None:
            notify_info(
                self.nvim,
                "Nothing is running. :MoltenGotoLastRun goes to the last cell run "
                f"(line {last.begin.lineno + 1})",
            )
        else:
            notify_info(self.nvim, "Nothing is running")

    def _last_run(self, kernels: List[MoltenKernel]) -> Optional[CodeCell]:
        best = None
        best_time = None
        for kernel in kernels:
            if kernel.last_run is None or kernel.last_run_time is None:
                continue
            if best_time is None or kernel.last_run_time > best_time:
                best, best_time = kernel.last_run, kernel.last_run_time
        return best

    @pynvim.command("MoltenGotoLastRun", sync=True, nargs=0)  # type: ignore
    @nvimui  # type: ignore
    def command_goto_last_run(self) -> None:
        """Jump to the cell run most recently (in any file). <C-o> jumps back."""
        last = self._last_run(self._kernels_for_goto())
        if last is None or not self._jump_to_cell(last):
            notify_info(self.nvim, "No cell has been run yet")

    @pynvim.command("MoltenPrev", sync=True, nargs="*")  # type: ignore
    @nvimui
    def command_prev(self, args: List[str]) -> None:
        count = -1
        if len(args) > 0:
            try:
                count = -int(args[0])
            except ValueError:
                count = -1
        self.command_next([str(count)])

    @pynvim.command("MoltenEnterOutput", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_enter_output_window(self) -> None:
        molten_kernels = self._get_current_buf_kernels(True)
        assert molten_kernels is not None

        # We can do this iff we ensure that different kernels don't contain code cells that overlap
        for kernel in molten_kernels:
            kernel.enter_output()

    @pynvim.command("MoltenOpenInBrowser", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_open_in_browser(self) -> None:
        molten_kernels = self._get_current_buf_kernels(True)
        assert molten_kernels is not None

        for kernel in molten_kernels:
            if kernel.open_in_browser():
                notify_info(self.nvim, "Opened in browser")
                return

    @pynvim.command("MoltenImagePopup", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_image_popup(self) -> None:
        molten_kernels = self._get_current_buf_kernels(True)
        assert molten_kernels is not None

        for kernel in molten_kernels:
            if kernel.open_image_popup():
                return

    @pynvim.command("MoltenEvaluateArgument", nargs="*", sync=True)  # type: ignore
    @nvimui
    def commnand_molten_evaluate_argument(self, args: List[str]) -> None:
        if len(args) > 0 and args[0] in map(
            lambda x: x.kernel_id, self.buffers[self.nvim.current.buffer.number]
        ):
            self._do_evaluate_expr(args[0], " ".join(args[1:]))
        else:
            self.kernel_check(
                f"MoltenEvaluateArgument %k {' '.join(args)}", self.nvim.current.buffer
            )

    @pynvim.function("MoltenRunQuiet", sync=True)  # type: ignore
    def function_run_quiet(self, args: List[Any]) -> Any:
        """
        Run `code` (args[0]) in the current buffer's kernel without attaching its output to the
        buffer: it goes to a hidden scratch buffer instead, so no cell's output is replaced. It
        runs in turn with the cells (molten's queue). Returns an id for MoltenQuietResult, or
        "" when the buffer has no kernel.
        """
        code = str(args[0]) if args else ""
        kernels = self._get_current_buf_kernels(False)
        if not kernels or not code.strip():
            return ""
        kern = kernels[0]
        buf = getattr(self, "_quiet_buf", None)
        if buf is None or not self.nvim.api.buf_is_valid(buf):
            buf = self.nvim.api.create_buf(False, True)
            self._quiet_buf = buf
        bufno = buf.number if hasattr(buf, "number") else int(buf)
        # the code goes into the hidden buffer and the run covers it: molten drops runs whose span
        # is empty, and their kernel messages would then go to the next cell
        hidden = self.nvim.buffers[bufno]
        lines = code.rstrip("\n").split("\n")
        busy = bool(getattr(self, "_quiet_runs", {}))  # other quiet runs still waiting there
        first = len(hidden) if busy and (len(hidden) > 1 or hidden[0] != "") else 0
        if first == 0:
            hidden[:] = lines
        else:
            hidden.append(lines)
        last = first + len(lines) - 1
        cell = CodeCell(
            self.nvim,
            DynamicPosition(self.nvim, self.extmark_namespace, bufno, first, 0),
            DynamicPosition(
                self.nvim, self.extmark_namespace, bufno, last, max(len(lines[-1]), 1), right_gravity=True
            ),
        )
        # the file's own "selected" / "last run" cells stay as they were
        keep = (kern.selected_cell, kern.last_run, kern.last_run_time)
        kern.run_code(code, cell)
        kern.selected_cell, kern.last_run, kern.last_run_time = keep
        self._quiet_runs = getattr(self, "_quiet_runs", {})
        self._quiet_count = getattr(self, "_quiet_count", 0) + 1
        qid = str(self._quiet_count)
        self._quiet_runs[qid] = (kern, cell)
        return qid

    @pynvim.function("MoltenQuietResult", sync=True)  # type: ignore
    def function_quiet_result(self, args: List[Any]) -> Any:
        """
        The result of a MoltenRunQuiet run: {done = false} while it runs, then {done = true,
        success = bool, text = its printed output / error}. Forgets the run once done.
        """
        runs = getattr(self, "_quiet_runs", {})
        qid = str(args[0]) if args else ""
        if qid not in runs:
            return {"done": True, "success": False, "text": "unknown run"}
        kern, cell = runs[qid]
        if cell not in kern.outputs:
            del runs[qid]
            return {"done": True, "success": False, "text": "the run was cancelled"}
        out = kern.outputs[cell].output
        if out.status != OutputStatus.DONE:
            return {"done": False}
        text = "".join(getattr(chunk, "text", "") for chunk in out.chunks)
        # don't keep it: it isn't part of any file (and mustn't end up in saved outputs)
        del kern.outputs[cell]
        kern.output_statuses.pop(cell, None)
        if kern.current_output == cell:
            kern.current_output = None
        del runs[qid]
        return {"done": True, "success": bool(out.success), "text": clean_up_text(text).strip()}

    @pynvim.command("MoltenEvaluateVisual", nargs="*", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_evaluate_visual(self, args) -> None:
        if len(args) > 0:
            kernel = args[0]
        else:
            self.kernel_check("MoltenEvaluateVisual %k", self.nvim.current.buffer)
            return
        _, lineno_begin, colno_begin, _ = self.nvim.funcs.getpos("'<")
        _, lineno_end, colno_end, _ = self.nvim.funcs.getpos("'>")

        if lineno_begin == 0 or colno_begin == 0 or lineno_end == 0 or colno_end == 0:
            notify_error(self.nvim, "No visual selection found")
            return

        span = (
            (
                lineno_begin - 1,
                min(colno_begin, len(self.nvim.funcs.getline(lineno_begin))) - 1,
            ),
            (
                lineno_end - 1,
                min(colno_end, len(self.nvim.funcs.getline(lineno_end))),
            ),
        )

        self._do_evaluate(kernel, span)

    @pynvim.function("MoltenEvaluateRange", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def evaulate_range(self, args) -> None:
        start_col, end_col = 1, 0
        kernel = None
        span = args
        if type(args[0]) == str:
            kernel = args[0]
            span = args[1:]

        if len(span) == 2:
            start_line, end_line = span
        elif len(span) == 4:
            start_line, end_line, start_col, end_col = span
        else:
            notify_error(self.nvim, f"Invalid args passed to MoltenEvaluateRange. Got: {args}")
            return

        if not kernel:
            self.kernel_check(
                f"call MoltenEvaluateRange('%k', {start_line}, {end_line}, {start_col}, {end_col})",
                self.nvim.current.buffer,
            )
            return

        span = (
            (start_line - 1, start_col - 1),
            (end_line - 1, end_col - 1),
        )

        self._do_evaluate(kernel.strip(), span)

    @pynvim.command("MoltenEvaluateOperator", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_evaluate_operator(self) -> None:
        self._initialize_if_necessary()

        self.nvim.options["operatorfunc"] = "MoltenOperatorfunc"
        self.nvim.feedkeys("g@")

    @pynvim.command("MoltenEvaluateLine", nargs="*", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_evaluate_line(self, args: List[str]) -> None:
        _, lineno, _, _, _ = self.nvim.funcs.getcurpos()
        lineno -= 1

        span = ((lineno, 0), (lineno, -1))

        if len(args) > 0 and args[0]:
            self._do_evaluate(args[0], span)
        else:
            self.kernel_check("MoltenEvaluateLine %k", self.nvim.current.buffer)

    def kernel_check(self, command: str, buffer: Buffer) -> None:
        """Figure out if there is more than one kernel attached to the given buffer. If there is,
        prompt the user for the kernel name, and run the given command with the new kernel subbed in
        for %k. If there is no kernel, throw an error. If there is one kernel, use it
        """
        self._initialize_if_necessary()

        kernels = self.buffers.get(buffer.number)
        if not kernels and self.options.auto_init_behavior != "raise":
            available_kernels = [(x, False) for x in get_available_kernels()]
            shared_kernels = [(x, True) for x in self.molten_kernels.keys()]
            PROMPT = "You Need to Initialize a Kernel First:"
            self.nvim.lua._prompt_init_and_run(available_kernels + shared_kernels, PROMPT, command)
        elif not kernels:  # and auto_init_behavior == "raise"
            raise MoltenException(
                "Molten is not initialized in this buffer; run `:MoltenInit` to initialize."
            )
        elif len(kernels) == 1:
            import re
            pat = r'(^|[^\\])%k'
            c = re.sub(pat, lambda x: x[1] + kernels[0].kernel_id, command)
            c = c.replace(r"\%k", "%k") # un-escape escaped chars
            try:
                self.nvim.command(c)
            except pynvim.api.common.NvimError as err:
                # the inner command's own "[Molten] ..." message (e.g. the server can't be
                # reached) comes back here as an error: pass it on as that message, not a traceback
                text = str(err)
                if "[Molten] " in text:
                    raise MoltenException(text.split("[Molten] ", 1)[1].strip()) from None
                raise
        else:
            PROMPT = "Please select a kernel:"
            available_kernels = [kernel.kernel_id for kernel in kernels]
            self.nvim.lua._select_and_run(available_kernels, PROMPT, command)

    @pynvim.command("MoltenReevaluateAll", nargs=0, sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_reevaluate_all(self) -> None:
        molten_kernels = self._get_current_buf_kernels(True)
        assert molten_kernels is not None

        for kernel in molten_kernels:
            kernel.reevaluate_all()

    @pynvim.command("MoltenReevaluateCell", nargs=0, sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_evaluate_cell(self) -> None:
        molten_kernels = self._get_current_buf_kernels(True)
        assert molten_kernels is not None

        # we can do this iff we ensure that different kernels don't contain code cells that overlap
        in_cell = False
        for kernel in molten_kernels:
            if kernel.reevaluate_cell():
                in_cell = True

        if not in_cell:
            notify_error(self.nvim, "Not in a cell")

    @pynvim.command("MoltenInterrupt", nargs="*", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_interrupt(self, args) -> None:
        molten_kernels = self._get_current_buf_kernels(True)
        assert molten_kernels is not None

        if len(args) > 0:
            kernel = args[0]
        else:
            self.kernel_check("MoltenInterrupt %k", self.nvim.current.buffer)
            return

        for molten in molten_kernels:
            if molten.kernel_id == kernel:
                molten.interrupt()
                return

        notify_error(self.nvim, f"Unable to find kernel: {kernel}")

    @pynvim.command("MoltenRestart", nargs="*", sync=True, bang=True)  # type: ignore
    @nvimui  # type: ignore
    def command_restart(self, args, bang) -> None:
        molten_kernels = self._get_current_buf_kernels(True)
        assert molten_kernels is not None

        if len(args) > 0:
            kernel = args[0]
        else:
            self.kernel_check(f"MoltenRestart{'!' if bang else ''} %k", self.nvim.current.buffer)
            return

        for molten in molten_kernels:
            if molten.kernel_id == kernel:
                molten.restart(delete_outputs=bang)
                return
        notify_error(self.nvim, f"Unable to find kernel: {kernel}")

    @pynvim.command("MoltenDelete", nargs=0, sync=True, bang=True)  # type: ignore
    @nvimui  # type: ignore
    def command_delete(self, bang) -> None:
        molten_kernels = self._get_current_buf_kernels(True)
        assert molten_kernels is not None

        for molten in molten_kernels:
            if bang:
                # Delete all cells in current buffer
                molten.clear_buffer(self.nvim.current.buffer.number)
            elif molten.selected_cell is not None:
                molten.delete_current_cell()
                return

    @pynvim.command("MoltenShowOutput", nargs=0, sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_show_output(self) -> None:
        self._initialize_if_necessary()

        molten_kernels = self._get_current_buf_kernels(True)
        assert molten_kernels is not None

        for molten in molten_kernels:
            if molten.current_output is not None:
                molten.should_show_floating_win = True
                self._update_interface()
                return

    @pynvim.command("MoltenHideOutput", nargs=0, sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_hide_output(self) -> None:
        molten_kernels = self._get_current_buf_kernels(False)
        if molten_kernels is None:
            # get the current buffer, and then search for it in all molten buffers
            cur_buf = self.nvim.current.buffer
            for moltenbuf in self.buffers.values():
                # if we find it, then we know this is a molten output, and we can safely quit and
                # call hide to hide it
                output_windows = map(
                    lambda x: x.display_buf, chain(*[o.outputs.values() for o in moltenbuf])
                )
                if cur_buf in output_windows:
                    self.nvim.command("q")
                    self.nvim.command(":MoltenHideOutput")
                    return
            return

        for molten in molten_kernels:
            molten.should_show_floating_win = False

        self._update_interface()

    @pynvim.command("MoltenImportOutput", nargs="*", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_import(self, args) -> None:
        self._initialize_if_necessary()

        buf = self.nvim.current.buffer
        if len(args) > 0:
            path = args[0]
        else:
            path = get_default_import_export_file(self.nvim, buf)

        if len(args) > 1:
            kernel = args[1]
        else:
            path = path.replace("%k", r"\%k")
            self.kernel_check(f"MoltenImportOutput {path} %k", buf)
            return

        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None
        for molten in kernels:
            if molten.kernel_id == kernel:
                import_outputs(self.nvim, molten, path)
                break

    @pynvim.command("MoltenExportOutput", nargs="*", sync=True, bang=True)  # type: ignore
    @nvimui  # type: ignore
    def command_export(self, args, bang: bool) -> None:
        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None

        buf = self.nvim.current.buffer
        if len(args) > 0:
            path = args[0]
        else:
            path = get_default_import_export_file(self.nvim, buf)

        if len(args) > 1:
            kernel = args[1]
        else:
            path = path.replace("%k", r"\%k")
            self.kernel_check(f"MoltenExportOutput{'!' if bang else ''} {path} %k", buf)
            return

        for molten in kernels:
            if molten.kernel_id == kernel:
                export_outputs(self.nvim, molten, path, bang)
                break

    @pynvim.command("MoltenSave", nargs="*", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_save(self, args) -> None:
        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None

        buf = self.nvim.current.buffer
        if len(args) > 0:
            path = args[0]
        else:
            path = get_default_save_file(self.options, buf)

        if len(args) > 1:
            kernel = args[1]
        else:
            path = path.replace("%k", r"\%k")
            self.kernel_check(f"MoltenSave {path} %k", buf)
            return

        dirname = os.path.dirname(path)
        if not os.path.exists(dirname):
            os.makedirs(dirname)

        for molten in kernels:
            if molten.kernel_id == kernel:
                with open(path, "w") as file:
                    json.dump(save(molten, buf.number), file)
                break
        notify_info(self.nvim, f"Saved kernel `{kernel}` to: {path}")

    @pynvim.function("MoltenSaveOutputs", sync=True)  # type: ignore
    def function_save_outputs(self, args: List[str]) -> bool:
        """Save the current buffer's outputs to args[0], quietly and without the kernel's name
        (for remote kernels that's a URL with the server token). Used by `molten.remote`, which
        supplies the kernel again when loading. Returns whether anything was saved."""
        kernels = self.buffers.get(self.nvim.current.buffer.number)
        if not kernels:
            return False
        path = args[0]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        buf = self.nvim.current.buffer
        data = save(kernels[0], buf.number)
        data["kernel"] = ""
        lines = buf.api.get_lines(0, -1, True)
        data["molten_remote_checksum"] = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
        # each cell's code, so its output can be put back on it after the file was edited
        for cell in data["cells"]:
            begin, end = cell["span"]["begin"]["lineno"], cell["span"]["end"]["lineno"]
            cell["text"] = lines[begin : end + 1]
        with open(path, "w") as file:
            json.dump(data, file)
        return True

    @pynvim.command("MoltenLoad", nargs="*", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_load(self, args) -> None:
        self._initialize_if_necessary()

        shared = False

        if len(args) > 0 and args[0] == "shared":
            shared = True
            args = args[1:]

        if len(args) > 0:
            path = args[0]
        else:
            path = get_default_save_file(self.options, self.nvim.current.buffer)

        if not os.path.exists(path):
            raise MoltenException(
                f"No saved outputs at {path} (that file is written by :MoltenSave). Outputs saved on :w "
                "for a remote kernel come back when you connect: :MoltenRemoteConnect / :MoltenRemoteAttach"
            )
        with open(path) as file:
            data = json.load(file)

        kernel = data.get("kernel") if isinstance(data, dict) else None
        remote = isinstance(kernel, str) and kernel.startswith(("http://", "https://"))
        existing = list(self.buffers.get(self.nvim.current.buffer.number) or [])
        if existing and not remote:
            raise MoltenException(
                "Molten is already initialized for this buffer; MoltenLoad initializes Molten."
            )
        # remote kernel (molten.remote reconnecting a file): _initialize_buffer replaces the
        # kernel(s) this file has, or keeps it if it's the same one. Refusing here left the file on
        # its old kernel without its outputs when attaching to another kernel.

        molten = None

        try:
            notify_info(self.nvim, f"Attempting to load from: {path}")

            MoltenIOError.assert_has_key(data, "version", int)
            if (version := data["version"]) != 1:
                raise MoltenIOError(f"Bad version: {version}")

            MoltenIOError.assert_has_key(data, "kernel", str)
            kernel_name = data["kernel"]

            molten = self._initialize_buffer(kernel_name, shared=shared)
            if molten and molten in existing:
                return  # already connected to this kernel: its outputs are already shown
            if molten:
                load(self.nvim, molten, self.nvim.current.buffer, data)

                self._update_interface()
        except MoltenIOError as err:
            if molten is not None:
                self._deinit_buffer([molten])

            raise MoltenException("Error while doing Molten IO: " + str(err))

    # Internal functions which are exposed to VimScript

    @pynvim.function("MoltenBufLeave", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def function_clear_interface(self, _: List[Any]) -> None:
        self._clear_on_buf_leave()

    @pynvim.function("MoltenOnBufferUnload", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def function_on_buffer_unload(self, _: Any) -> None:
        abuf_str = self.nvim.funcs.expand("<abuf>")
        if not abuf_str:
            return

        molten = self.buffers.get(int(abuf_str))
        if molten is None:
            return

        self._deinit_buffer(molten)

    @pynvim.function("MoltenOnExitPre", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def function_on_exit_pre(self, _: Any) -> None:
        self._deinitialize()

    @pynvim.function("MoltenTick", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def function_molten_tick(self, _: Any) -> None:
        self._initialize_if_necessary()

        molten_kernels = self._get_current_buf_kernels(False)
        if molten_kernels is None:
            return

        for m in molten_kernels:
            m.tick()

    @pynvim.function("MoltenTickInput", sync=False)  # type: ignore
    @nvimui  # type: ignore
    def function_molten_tick_input(self, _: Any) -> None:
        self._initialize_if_necessary()

        molten_kernels = self._get_current_buf_kernels(False)
        if molten_kernels is None:
            return

        for m in molten_kernels:
            m.tick_input()

    @pynvim.function("MoltenSendStdin", sync=False)  # type: ignore
    @nvimui  # type: ignore
    def function_molten_send_stdin(self, args: Tuple[str, str]) -> None:
        molten_kernels = self._get_current_buf_kernels(False)
        if molten_kernels is None:
            return

        for m in molten_kernels:
            if m.kernel_id == args[0]:
                m.send_stdin(args[1])

    @pynvim.function("MoltenUpdateInterface", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def function_update_interface(self, _: Any) -> None:
        self._update_interface()

    @pynvim.function("MoltenOnCursorMoved", sync=True)
    @nvimui
    def function_on_cursor_moved(self, _) -> None:
        self._on_cursor_moved()

    @pynvim.function("MoltenOnWinScrolled", sync=True)
    @nvimui
    def function_on_win_scrolled(self, _) -> None:
        self._on_cursor_moved(scrolled=True)

    @pynvim.function("MoltenOperatorfunc", sync=True)
    @nvimui
    def function_molten_operatorfunc(self, args) -> None:
        if not args:
            return

        kind = args[0]

        _, lineno_begin, colno_begin, _ = self.nvim.funcs.getpos("'[")
        _, lineno_end, colno_end, _ = self.nvim.funcs.getpos("']")

        if kind == "line":
            colno_begin = 1
            colno_end = 0
        elif kind == "char":
            colno_begin = min(colno_begin, len(self.nvim.funcs.getline(lineno_begin)))
            colno_end = min(colno_end, len(self.nvim.funcs.getline(lineno_end))) + 1
        else:
            raise MoltenException(f"this kind of selection is not supported: '{kind}'")

        span = (
            (lineno_begin, colno_begin),
            (lineno_end, colno_end),
        )

        self.kernel_check(
            f"call MoltenEvaluateRange('%k', {span[0][0]}, {span[1][0]}, {span[0][1]}, {span[1][1]})",
            self.nvim.current.buffer,
        )

    @pynvim.function("MoltenDefineCell", sync=True)
    def function_molten_define_cell(self, args: List[int]) -> None:
        if not args:
            return

        molten_kernels = self._get_current_buf_kernels(True)
        assert molten_kernels is not None
        assert self.canvas is not None

        start = args[0]
        end = args[1]

        if len(args) == 3:
            kernel = args[2]
        elif len(self.buffers[self.nvim.current.buffer.number]) == 1:
            kernel = self.buffers[self.nvim.current.buffer.number][0].kernel_id
        else:
            raise MoltenException(
                "MoltenDefineCell called without a kernel argument while multiple kernels are active"
            )

        bufno = self.nvim.current.buffer.number
        span = CodeCell(
            self.nvim,
            DynamicPosition(self.nvim, self.extmark_namespace, bufno, start - 1, 0),
            DynamicPosition(
                self.nvim, self.extmark_namespace, bufno, end - 1, -1, right_gravity=True
            ),
        )

        for molten in molten_kernels:
            if molten.kernel_id == kernel:
                molten.outputs[span] = OutputBuffer(
                    self.nvim, self.canvas, molten.extmark_namespace, self.options
                )
                break

    @pynvim.command("MoltenToggleVirtual", nargs="0", sync=True, bang=True)  # type: ignore
    @nvimui  # type: ignore
    def command_toggle_virtual(self, args: List[Any], bang: bool) -> None:
        """
        Toggle the virtual-text output on/off for the cell under the cursor.
        With a bang (`:MoltenToggleVirtual!`), toggle ALL cells in this buffer.
        """
        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None

        # If called with !, toggle EVERY cell
        if bang:
            # if any cell is currently visible, hide all; otherwise show all
            any_visible = any(
                outbuf.virt_text_id is not None and not outbuf.virt_hidden
                for kern in kernels
                for outbuf in kern.outputs.values()
            )
            for kern in kernels:
                for cell, outbuf in kern.outputs.items():
                    if any_visible:
                        outbuf.clear_virt_output(cell.end.bufno)
                    else:
                        outbuf.virt_hidden = False
                        outbuf.show_virtual_output(cell.end)
            return

        # Otherwise, just toggle the cell under the cursor
        for kern in kernels:
            cell = kern._get_selected_span()
            if cell is not None:
                outbuf = kern.outputs[cell]
                outbuf.toggle_virtual_output(cell.end)
                return

    @pynvim.command("MoltenToggleAnimation", nargs="?", sync=True, bang=True)  # type: ignore
    @nvimui  # type: ignore
    def command_toggle_animation(self, args: List[Any], bang: bool) -> None:
        """
        Play / stop the matplotlib animation (`anim.to_jshtml()`) in the output of the cell under
        the cursor. `:MoltenToggleAnimation` plays it in place (needs
        `molten_image_provider = "snacks.nvim"`); `:MoltenToggleAnimation text` plays it as
        coloured text in a pop-up window (any terminal; needs ImageMagick). Without an argument,
        `g:molten_animation_mode` ("image" or "text") decides. With a bang, stop every animation
        that is playing.
        """
        if bang:
            self.nvim.exec_lua("require('molten.animation').stop_all()")
            return
        mode = (args[0] if args else None) or self.nvim.vars.get("molten_animation_mode") or "popup"
        if mode == "image":
            mode = "inline"  # the old name
        if mode not in ("popup", "inline", "text"):
            notify_warn(self.nvim, f"Unknown animation mode {mode!r}: use popup, inline or text")
            return
        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None
        if mode != "text" and self.options.image_provider != "snacks.nvim":
            notify_warn(
                self.nvim,
                "Playing animations in place needs molten_image_provider = \"snacks.nvim\"; "
                "use :MoltenToggleAnimation text to play it as text",
            )
            return
        for kern in kernels:
            cell = kern._get_selected_span()
            if cell is None:
                continue
            for chunk in kern.outputs[cell].output.chunks:
                if isinstance(chunk, AnimationOutputChunk):
                    if mode == "inline" and not chunk.img_identifier:
                        notify_warn(self.nvim, "Show the output first (it's hidden)")
                        return
                    if not all(os.path.exists(f) for f in chunk.frames):
                        # molten's temporary files are removed when a kernel is shut down for a
                        # buffer; the frames are still in the output, so write them again
                        html = (chunk.jupyter_data or {}).get("text/html", "")
                        frames, _ = animation_frames_from_html(html)
                        if not frames:
                            notify_warn(self.nvim, "The animation's frames are gone; run the cell again")
                            return
                        import base64

                        paths = []
                        for ext, b64 in frames:
                            with kern.runtime._alloc_file(ext, "wb") as (path, file):
                                file.write(base64.b64decode(b64))  # type: ignore
                            paths.append(path)
                        chunk.frames = paths
                    playing = self.nvim.exec_lua(
                        "return require('molten.animation').toggle(...)",
                        # the inline copy and the output window's copy (see ImageOutputChunk.place)
                        ["virt-" + chunk.img_path, chunk.img_path],
                        chunk.frames,
                        chunk.interval_ms,
                        mode,
                    )
                    if playing and mode == "inline":
                        notify_info(
                            self.nvim,
                            f"Loading {len(chunk.frames)} frames; it starts playing when they're all "
                            "ready. Run it again to stop",
                        )
                    elif playing and mode == "popup":
                        notify_info(
                            self.nvim,
                            f"Loading {len(chunk.frames)} frames in a pop-up; it starts playing when "
                            "they're all ready. q closes it, <Space> pauses",
                        )
                    elif playing:
                        notify_info(
                            self.nvim,
                            f"Converting {len(chunk.frames)} frames to text; a pop-up opens when "
                            "they're ready. q closes it, <Space> pauses",
                        )
                    return
        # a video embedded as HTML (anim.to_html5_video()): play its frames the same way
        video = self._html_video()
        if video is not None:
            if mode == "inline":
                mode = "popup"  # there is no image in the output to animate in place
            got = self._video_frames(video[0])
            if got is None:
                return
            frames, interval = got
            playing = self.nvim.exec_lua(
                "return require('molten.animation').toggle(...)", [], frames, interval, mode
            )
            if playing:
                notify_info(
                    self.nvim,
                    f"Loading {len(frames)} frames of the video; it starts playing when they're "
                    "ready. q closes it, <Space> pauses (<leader>jf plays it in your video player)",
                )
            return
        notify_warn(self.nvim, "No animation in the output of the cell under the cursor")

    def _html_video(self) -> Optional[Tuple[str, str, str]]:
        """A video embedded in the output of the cell under the cursor as HTML (matplotlib's
        `anim.to_html5_video()`, `IPython.display.Video(..., embed=True)`): written to a temporary
        file. Returns (path, extension, html) or None."""
        import base64
        import re

        for kern in self._get_current_buf_kernels(False) or []:
            cell = kern._get_selected_span()
            if cell is None or cell not in kern.outputs:
                continue
            for c in kern.outputs[cell].output.chunks:
                html = (getattr(c, "jupyter_data", None) or {}).get("text/html")
                if isinstance(html, list):
                    html = "".join(html)
                if not isinstance(html, str):
                    continue
                m = re.search(r'src="data:video/([\w.+-]+);base64,([^"]+)"', html)
                if not m:
                    continue
                ext = {"quicktime": "mov", "ogg": "ogv", "x-matroska": "mkv"}.get(m.group(1), m.group(1))
                cache = getattr(self, "_html_videos", {})
                self._html_videos = cache
                key = hash(html)
                if key in cache and os.path.exists(cache[key]):
                    return cache[key], ext, html
                with kern.runtime._alloc_file(ext, "wb") as (path, file):
                    file.write(base64.b64decode(re.sub(r"\s", "", m.group(2))))  # type: ignore
                cache[key] = path
                return path, ext, html
        return None

    def _video_frames(self, video: str) -> Optional[Tuple[List[str], float]]:
        """The frames of a video file as PNGs (ffmpeg), and the time per frame in ms."""
        import shutil
        import subprocess
        import tempfile

        cache = getattr(self, "_video_frame_cache", {})
        self._video_frame_cache = cache
        if video in cache and all(os.path.exists(f) for f in cache[video][0]):
            return cache[video]
        if not shutil.which("ffmpeg"):
            notify_warn(self.nvim, "Playing a video output needs ffmpeg (brew install ffmpeg)")
            return None
        interval = 100.0
        if shutil.which("ffprobe"):
            rate = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=r_frame_rate", "-of", "csv=p=0", video],
                capture_output=True, text=True,
            ).stdout.strip()
            try:
                num, den = (rate.split("/") + ["1"])[:2]
                if float(num) > 0:
                    interval = 1000.0 * float(den) / float(num)
            except ValueError:
                pass
        folder = tempfile.mkdtemp(prefix="molten-video-frames-")
        res = subprocess.run(["ffmpeg", "-v", "error", "-i", video, os.path.join(folder, "frame_%05d.png")],
                             capture_output=True, text=True)
        frames = sorted(os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(".png"))
        if res.returncode != 0 or not frames:
            notify_warn(self.nvim, "Couldn't take the video apart: " + (res.stderr or "").strip()[-200:])
            return None
        cache[video] = (frames, interval)
        return frames, interval

    def _save_html_video(self, video: Tuple[str, str, str], args: List[Any]) -> None:
        """MoltenSaveAnimation for a video output: copy it, or convert it with ffmpeg."""
        import shutil
        import subprocess

        path, vext, html = video
        if not args or not str(args[0]).strip():
            name = self.nvim.funcs.expand("%:p:r") or os.path.join(os.getcwd(), "animation")
            self.nvim.exec_lua("require('molten.animation').ask_save_path(...)", name + "_animation." + vext)
            return
        raw = str(args[0]).strip()
        is_dir = raw.endswith("/") or raw.endswith(os.sep)
        target = self.nvim.funcs.fnamemodify(os.path.expanduser(raw), ":p")
        ext = "" if is_dir else os.path.splitext(target)[1].lower().lstrip(".")
        os.makedirs(target if is_dir else os.path.dirname(target), exist_ok=True)
        if ext == "html":
            with open(target, "w", encoding="utf-8") as f:
                f.write(f"<!doctype html>\n<html><head><meta charset='utf-8'></head><body>\n{html}\n</body></html>\n")
            notify_info(self.nvim, f"Saved the video to {target} (opens in a browser)")
            return
        if ext == vext:
            shutil.copyfile(path, target)
            notify_info(self.nvim, f"Saved the video to {target}")
            return
        if not shutil.which("ffmpeg"):
            notify_warn(self.nvim, f"Saving as .{ext or 'frames'} needs ffmpeg (brew install ffmpeg); .{vext} works without it")
            return
        if is_dir:
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", path, os.path.join(target, "frame_%05d.png")]
        elif ext == "gif":
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", path, "-vf",
                   "split[a][b];[a]palettegen[p];[b][p]paletteuse", "-loop", "0", target]
        elif ext in ("mp4", "mov", "mkv", "webm"):
            codec = ["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "30"] if ext == "webm" else \
                ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18"]
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", path, *codec, target]
        else:
            notify_warn(self.nvim, f"Can't save as .{ext or '?'}: use .{vext}, .gif, .mp4, .mov, .webm, .mkv, .html or a folder/")
            return
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            notify_info(self.nvim, f"Saved the video to {target}")
        else:
            notify_warn(self.nvim, "Couldn't convert the video: " + (res.stderr or "").strip()[-300:])

    @pynvim.command("MoltenSaveAnimation", nargs="?", sync=True, complete="file")  # type: ignore
    @nvimui  # type: ignore
    def command_save_animation(self, args: List[Any]) -> None:
        """
        Save the matplotlib animation in the output of the cell under the cursor, at its original
        resolution: `.gif` (ImageMagick), `.mp4` / `.mov` / `.webm` / `.mkv` (ffmpeg), `.html`
        (the original player, opens in a browser), or a folder (ends with `/`: one PNG per frame).
        Without a path, asks for one.
        """
        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None
        chunk = None
        for kern in kernels:
            cell = kern._get_selected_span()
            if cell is None:
                continue
            for c in kern.outputs[cell].output.chunks:
                if isinstance(c, AnimationOutputChunk):
                    chunk = c
                    break
            if chunk is not None:
                break
        if chunk is None:
            video = self._html_video()
            if video is not None:
                return self._save_html_video(video, args)
            notify_warn(self.nvim, "No animation in the output of the cell under the cursor")
            return
        html = (chunk.jupyter_data or {}).get("text/html", "")
        frames, interval = animation_frames_from_html(html)
        if not frames:
            notify_warn(self.nvim, "Couldn't find the animation's frames in the output")
            return

        if not args or not str(args[0]).strip():
            name = self.nvim.funcs.expand("%:p:r") or os.path.join(os.getcwd(), "animation")
            self.nvim.exec_lua(
                "require('molten.animation').ask_save_path(...)", name + "_animation.gif"
            )
            return

        raw = str(args[0]).strip()
        is_dir = raw.endswith("/") or raw.endswith(os.sep)
        target = self.nvim.funcs.fnamemodify(os.path.expanduser(raw), ":p")
        ext = "" if is_dir else os.path.splitext(target)[1].lower().lstrip(".")
        if not is_dir and ext not in ("gif", "mp4", "mov", "webm", "mkv", "html"):
            notify_warn(
                self.nvim,
                f"Can't save as .{ext or '?'}: use .gif, .mp4, .mov, .webm, .mkv, .html, "
                "or a folder ending in / (one PNG per frame)",
            )
            return
        parent = target if is_dir else os.path.dirname(target)
        os.makedirs(parent, exist_ok=True)

        if ext == "html":
            with open(target, "w", encoding="utf-8") as f:
                f.write(f"<!doctype html>\n<html><head><meta charset='utf-8'></head><body>\n{html}\n</body></html>\n")
            notify_info(self.nvim, f"Saved the animation to {target} (opens in a browser)")
            return

        import base64
        import tempfile

        folder = target if is_dir else tempfile.mkdtemp(prefix="molten-anim-")
        files = []
        for i, (fext, b64) in enumerate(frames, 1):
            path = os.path.join(folder, f"frame_{i:05d}.{fext}")
            with open(path, "wb") as f:
                f.write(base64.b64decode(b64))
            files.append(path)
        if is_dir:
            notify_info(self.nvim, f"Saved {len(files)} frames to {folder}")
            return
        # assembling a gif / video takes a while: done in the background, a message says when
        self.nvim.exec_lua(
            "require('molten.animation').save(...)", files, interval, target, folder
        )

    @pynvim.command("MoltenOpenVideo", nargs="0", sync=True, bang=True)  # type: ignore
    @nvimui  # type: ignore
    def command_open_video(self, _args: List[Any], bang: bool) -> None:
        """
        Play the matplotlib animation in the output of the cell under the cursor as a video, in
        a video player outside Neovim (`g:molten_video_player`). Run it again to close the player.
        The video is kept in one file (`g:molten_video_file`): on a cell without an animation it
        opens the last one again; another cell's animation replaces it and reloads the player.
        With a bang, close the player.
        """
        state = self.nvim.exec_lua("return require('molten.video').state()")
        if bang:
            self.nvim.exec_lua("require('molten.video').close()")
            return

        chunk = None
        kernels = self._get_current_buf_kernels(False) or []
        for kern in kernels:
            cell = kern._get_selected_span()
            if cell is None or cell not in kern.outputs:
                continue
            for c in kern.outputs[cell].output.chunks:
                if isinstance(c, AnimationOutputChunk):
                    chunk = c
                    break
            if chunk is not None:
                break

        video = self._html_video() if chunk is None else None
        if video is not None:
            import hashlib

            vid_id = hashlib.sha1(video[2].encode("utf-8", "replace")).hexdigest()[:16]
            if state.get("open") and state.get("open_id") == vid_id:
                self.nvim.exec_lua("require('molten.video').close()")
                return
            if state.get("exists") and state.get("stored_id") == vid_id:
                self.nvim.exec_lua("require('molten.video').open(...)", vid_id)
                return
            source = self.nvim.funcs.expand("%:t") or None
            self.nvim.exec_lua("require('molten.video').store_and_open(...)", video[0], vid_id, source)
            return
        if chunk is None:
            # no animation here: close the player, or open the remembered video again
            if state.get("open"):
                self.nvim.exec_lua("require('molten.video').close()")
            elif state.get("exists"):
                self.nvim.exec_lua("require('molten.video').open(...)", state.get("stored_id"), True)
            else:
                notify_warn(self.nvim, "No animation in the output of the cell under the cursor")
            return

        html = (chunk.jupyter_data or {}).get("text/html", "")
        import hashlib

        anim_id = hashlib.sha1(html.encode("utf-8", "replace")).hexdigest()[:16]
        if state.get("open") and state.get("open_id") == anim_id:
            self.nvim.exec_lua("require('molten.video').close()")  # the same key closes it
            return
        if state.get("exists") and state.get("stored_id") == anim_id:
            self.nvim.exec_lua("require('molten.video').open(...)", anim_id)  # already encoded
            return

        frames, interval = animation_frames_from_html(html)
        if not frames:
            notify_warn(self.nvim, "Couldn't find the animation's frames in the output")
            return
        import base64
        import tempfile

        folder = tempfile.mkdtemp(prefix="molten-video-")
        files = []
        for i, (fext, b64) in enumerate(frames, 1):
            path = os.path.join(folder, f"frame_{i:05d}.{fext}")
            with open(path, "wb") as f:
                f.write(base64.b64decode(b64))
            files.append(path)
        source = self.nvim.funcs.expand("%:t") or None
        self.nvim.exec_lua(
            "require('molten.video').encode_and_open(...)", files, interval, folder, anim_id, source
        )

    @pynvim.command("MoltenToggleExpandOutput", nargs="0", sync=True, bang=True)  # type: ignore
    @nvimui  # type: ignore
    def command_toggle_expand_output(self, args: List[Any], bang: bool) -> None:
        """
        Expand the inline (virtual text) output of the cell under the cursor to its full length,
        or collapse it back to `molten_virt_text_max_lines`. With a bang, do it for every cell in
        the buffer: expand them all, or collapse them all if they're all expanded already.
        """
        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None

        if not self.options.virt_text_output:
            notify_warn(
                self.nvim,
                "Inline output is off (molten_virt_text_output = false); "
                "use :MoltenEnterOutput to see the whole output",
            )
            return

        if bang:
            outputs = [(cell, out) for kern in kernels for cell, out in kern.outputs.items()]
            expand = any(not out.virt_expanded for _, out in outputs)
            for cell, out in outputs:
                out.set_virt_expanded(cell.end, expand)
            return

        for kern in kernels:
            cell = kern._get_selected_span()
            if cell is not None:
                out = kern.outputs[cell]
                out.set_virt_expanded(cell.end, not out.virt_expanded)
                return
        notify_warn(self.nvim, "Put the cursor in a cell that has output")

    def _output_images(self) -> Optional[List[str]]:
        """image files in the output of the cell under the cursor (written again if molten's
        temporary copy is gone); None (after a message) if there are none"""
        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None
        for kern in kernels:
            cell = kern._get_selected_span()
            if cell is None or cell not in kern.outputs:
                continue
            paths = []
            for chunk in kern.outputs[cell].output.chunks:
                if not isinstance(chunk, ImageOutputChunk):
                    continue
                if isinstance(chunk, AnimationOutputChunk):
                    path = chunk.frames[0] if chunk.frames else chunk.img_path
                else:
                    path = chunk.img_path
                if not os.path.exists(path):
                    data = chunk.jupyter_data or {}
                    for mime, ext in (("image/png", "png"), ("image/jpeg", "jpg")):
                        if data.get(mime):
                            import base64

                            b64 = data[mime]
                            if isinstance(b64, list):
                                b64 = "".join(b64)
                            with kern.runtime._alloc_file(ext, "wb") as (new_path, file):
                                file.write(base64.b64decode(b64))  # type: ignore
                            path = new_path
                            break
                if os.path.exists(path):
                    paths.append(path)
            if paths:
                return paths
        notify_warn(self.nvim, "No image in the output of the cell under the cursor")
        return None

    @pynvim.command("MoltenCopyImage", nargs="0", sync=True)  # type: ignore
    @nvimui  # type: ignore
    def command_copy_image(self, _args: List[Any]) -> None:
        """
        Copy the image in the output of the cell under the cursor to the system clipboard (paste
        it into another app). With several images, asks which one.
        """
        paths = self._output_images()
        if paths:
            self.nvim.exec_lua("require('molten.image_clip').copy(...)", paths)

    @pynvim.command("MoltenSaveImage", nargs="?", sync=True, complete="file")  # type: ignore
    @nvimui  # type: ignore
    def command_save_image(self, args: List[Any]) -> None:
        """
        Save the image in the output of the cell under the cursor to a file. The extension picks
        the format (.png as it is; .jpg, .pdf, .tiff... converted). Without a path, asks for one.
        """
        paths = self._output_images()
        if not paths:
            return
        target = str(args[0]).strip() if args else ""
        base = self.nvim.funcs.expand("%:p:r") or os.path.join(os.getcwd(), "figure")
        self.nvim.exec_lua(
            "require('molten.image_clip').save(...)", paths, target, base + "_figure.png"
        )

    @pynvim.command("MoltenYankOutput", nargs="0", sync=True, bang=True)  # type: ignore
    @nvimui  # type: ignore
    def command_yank_output(self, _args: List[Any], bang: bool) -> None:
        """
        Yank the output of the cell under the cursor.
        With a bang (`:MoltenYankOutput!`), yank to the system clipboard.
        """
        kernels = self._get_current_buf_kernels(True)
        assert kernels is not None

        for kern in kernels:
            cell = kern._get_selected_span()
            if cell is None or cell not in kern.outputs:
                continue

            outbuf: OutputBuffer = kern.outputs[cell]
            # build the plain-text output (not virtual)
            bufno = self.nvim.current.buffer.number
            # Get window width for proper text wrapping
            win_width = self.nvim.current.window.width
            shape = (0, 0, win_width, 0)  # (win_col, win_row, win_width, win_height)
            lines, _ = outbuf.build_output_text(shape, bufno, False, images=False)
            lines = lines[1:]  # Remove header
            if not lines:
                notify_warn(
                    self.nvim,
                    "No output to yank.",
                )
                return

            text = "\n".join(lines)
            # the system clipboard ("+) with a bang; otherwise the default register ("), plus the
            # system clipboard when 'clipboard' says the default register is the clipboard (as
            # with clipboard=unnamedplus, where p pastes from "+ and ignores ")
            regs = ["+"] if bang else ['"']
            if not bang:
                clipboard = str(self.nvim.options.get("clipboard", ""))
                if "unnamedplus" in clipboard:
                    regs.append("+")
                elif "unnamed" in clipboard:
                    regs.append("*")
            for reg in regs:
                try:
                    self.nvim.funcs.setreg(reg, text)
                except Exception:
                    pass  # no clipboard tool available: the default register still has it
            n = len(text.rstrip("\n").split("\n"))
            notify_info(
                self.nvim,
                f"Copied the output ({n} line{'s' if n != 1 else ''})"
                + (" to the clipboard" if "+" in regs or "*" in regs else ""),
            )
            return

