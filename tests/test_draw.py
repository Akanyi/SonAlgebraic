"""SYS.DRAW 句柄类型、可执行文件链接与 SDL 渲染事件契约。"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from conftest import build_temp, expect_error, require_sdl3, requires_c_compiler, requires_native_compiler
from sonalgebraic.driver.compiler import build_exe, find_c_compiler, run_c_compiler
from sonalgebraic.backend.c_runtime import RUNTIME_HEADER
from sonalgebraic.backend.runtime_slicer import runtime_impl_for


def test_draw_window_and_texture_are_distinct_handles() -> None:
    expect_error('''10 USE SYS.DRAW AS D
20 SUB main AS PUBLIC AS VOID
30 DIM image AS HANDLE AS DRAW_TEXTURE AS VAR
40 PRINT D.PRESENT(image)
50 .ENDSUB
60 CALL main
70 END
''', "类型不兼容")


_CANVAS = '''10 USE SYS.DRAW AS D
20 SUB {entry} AS PUBLIC AS VOID
30 SCOPE
40 DIM win AS MANAGED HANDLE AS DRAW_WINDOW = D.WINDOW("SA Draw", 80, 60)
50 IF win = NULL THEN
60 PRINT D.LAST_ERROR()
70 RETURN
80 .ENDIF
90 PRINT D.SET_TITLE(win, "Draw 2D") AND D.SET_LOGICAL_SIZE(win, 40, 30)
100 PRINT D.WINDOW_ID(win) > 0 AND D.OUTPUT_WIDTH(win) >= 80 AND D.OUTPUT_HEIGHT(win) >= 60
110 PRINT D.CLEAR(win, D.RGBA(0, 0, 0, 255)) AND D.FILL_TRIANGLE(win, 2.5, 2.5, 12.0, 2.5, 2.5, 12.0, D.RGBA(100, 200, 255, 128)) AND D.PRESENT(win)
120 PRINT D.WAIT_EVENT(-2)
130 PRINT D.LAST_ERROR()
140 .ENDSCOPE
150 PRINT D.WAIT_EVENT(-1)
160 .ENDSUB
'''


@pytest.mark.e2e
@pytest.mark.parametrize("backend", [
    pytest.param("c", marks=requires_c_compiler),
    pytest.param("native", marks=requires_native_compiler),
])
@pytest.mark.parametrize("module", [False, True], ids=["single", "module"])
def test_draw_build_and_managed_scope_exit(backend: str, module: bool) -> None:
    require_sdl3()
    with build_temp("draw-app-", "draw-tests") as temp:
        root = Path(temp)
        source = root / "app.sa"
        if module:
            # 只有依赖模块使用 SDL3；主程序的 runtime 闭包也必须带上它。
            (root / "canvas.sa").write_text(_CANVAS.format(entry="render"), encoding="utf-8")
            source.write_text('''10 USE CANVAS AS C
20 SUB main AS PUBLIC AS VOID
30 CALL C.render
40 .ENDSUB
50 CALL main
60 END
''', encoding="utf-8")
        else:
            source.write_text(_CANVAS.format(entry="main") + "170 CALL main\n180 END\n", encoding="utf-8")
        exe = source.with_suffix(".exe")
        build_exe(source, exe, keep_c=False, backend=backend)
        if sys.platform == "win32":
            assert (root / "SDL3.dll").is_file()
        result = subprocess.run([str(exe)], cwd=root, env=_software_rendering(), capture_output=True,
                                text=True, encoding="utf-8", timeout=20)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["1", "1", "1", "-1", "invalid drawing event timeout", "0"]


def _software_rendering() -> dict[str, str]:
    return dict(os.environ, SDL_VIDEO_DRIVER="dummy", SDL_RENDER_DRIVER="software")


_PROBE = r'''
#include <assert.h>

static void check_pixel(SDL_Surface* frame, int x, int y, int red, int green, int blue) {
    Uint8 r, g, b, a;
    assert(SDL_ReadSurfacePixel(frame, x, y, &r, &g, &b, &a));
    assert(abs(r - red) <= 1 && abs(g - green) <= 1 && abs(b - blue) <= 1);
}

static void check_rendering(SaHandle win, SaHandle other) {
    assert(sa_draw_clear(win, sa_draw_rgba(0, 0, 0, 255)));
    assert(sa_draw_set_clip(win, 4, 4, 8, 8));
    assert(sa_draw_fill_rect(win, 0, 0, 20, 20, sa_draw_rgba(240, 0, 0, 128)));
    assert(sa_draw_reset_clip(win));
    assert(sa_draw_fill_circle(win, 24, 12, 4, sa_draw_rgba(0, 128, 0, 128)));

    SDL_Surface* tile = SDL_CreateSurface(2, 1, SDL_PIXELFORMAT_RGBA32);
    assert(tile);
    assert(SDL_WriteSurfacePixel(tile, 0, 0, 255, 255, 0, 255));
    assert(SDL_WriteSurfacePixel(tile, 1, 0, 0, 0, 255, 255));
    assert(SDL_SaveBMP(tile, "tile.bmp"));
    SDL_DestroySurface(tile);

    SaHandle image = sa_draw_load_texture(win, "tile.bmp");
    assert(image && sa_draw_texture_width(image) == 2 && sa_draw_texture_height(image) == 1);
    assert(!sa_draw_blit(other, image, 0, 0, 2, 2, 0));
    assert(!sa_draw_blit_region(win, image, 1, 0, 2, 1, 30, 12, 8, 4, 90));
    assert(sa_draw_blit_region(win, image, 1, 0, 1, 1, 30, 12, 8, 4, 90));

    SDL_Window* window = SDL_GetWindowFromID((SDL_WindowID)sa_draw_window_id(win));
    SDL_Surface* frame = SDL_RenderReadPixels(SDL_GetRenderer(window), NULL);
    assert(frame);
    check_pixel(frame, 6, 6, 120, 0, 0);    // 透明红色位于剪裁内
    check_pixel(frame, 2, 6, 0, 0, 0);      // 剪裁外仍是背景
    check_pixel(frame, 24, 12, 0, 64, 0);   // 图元混合
    check_pixel(frame, 34, 11, 0, 0, 255);  // 子图旋转后覆盖这里
    check_pixel(frame, 30, 13, 0, 0, 0);
    SDL_DestroySurface(frame);
    assert(sa_draw_present(win));

    long long old_id = sa_draw_window_id(win);
    assert(sa_draw_close(win));
    assert(sa_draw_texture_width(image) == -1);
    SaHandle replacement = sa_draw_load_texture(other, "tile.bmp");
    assert(replacement && replacement != image);
    sa_draw_texture_drop(image);
    assert(sa_draw_texture_width(replacement) == 2);
    assert(sa_draw_close_texture(replacement));

    SDL_FlushEvents(SDL_EVENT_FIRST, SDL_EVENT_LAST);
    SDL_Event stale = {.type = SDL_EVENT_WINDOW_CLOSE_REQUESTED};
    stale.window.windowID = (SDL_WindowID)old_id;
    assert(SDL_PushEvent(&stale));
    assert(sa_draw_poll_event() == 0);
}

static void check_events(SaHandle win) {
    assert(sa_draw_set_logical_size(win, 40, 30));
    assert(sa_draw_text_input(win, 1));
    SDL_WindowID id = (SDL_WindowID)sa_draw_window_id(win);
    SDL_PumpEvents();
    SDL_FlushEvents(SDL_EVENT_FIRST, SDL_EVENT_LAST);

    SDL_Event mouse = {.type = SDL_EVENT_MOUSE_BUTTON_DOWN};
    mouse.button.windowID = id;
    mouse.button.button = SDL_BUTTON_LEFT;
    mouse.button.x = 40;
    mouse.button.y = 30;
    assert(SDL_PushEvent(&mouse));
    assert(sa_draw_wait_event(100) == 8); // EVENT_MOUSE_DOWN
    assert(sa_draw_event_window_id() == id && sa_draw_event_button() == 1);
    assert(sa_draw_event_x() == 20 && sa_draw_event_y() == 15);

    SDL_Event key = {.type = SDL_EVENT_KEY_DOWN};
    key.key.windowID = id;
    key.key.key = SDLK_ESCAPE;
    key.key.repeat = true;
    assert(SDL_PushEvent(&key));

    SDL_Event text = {.type = SDL_EVENT_TEXT_INPUT};
    text.text.windowID = id;
    char typed[] = "\xe4\xbd\xa0\xe5\xa5\xbd";
    text.text.text = typed;
    assert(SDL_PushEvent(&text));

    // SDL may end the previous pump cycle at a sentinel before these new events.
    long long key_event = sa_draw_poll_event();
    assert((key_event ? key_event : sa_draw_poll_event()) == 5); // EVENT_KEY_DOWN
    assert(sa_draw_event_repeat() && sa_draw_event_button() == 0);
    char* key_name = sa_draw_event_key();
    assert(strcmp(key_name, "Escape") == 0);
    free(key_name);

    assert(sa_draw_poll_event() == 11); // EVENT_TEXT_INPUT
    typed[0] = '\0';
    char* snapshot = sa_draw_event_text();
    assert(strcmp(snapshot, "\xe4\xbd\xa0\xe5\xa5\xbd") == 0);

    SDL_Event close = {.type = SDL_EVENT_WINDOW_CLOSE_REQUESTED};
    close.window.windowID = id;
    assert(SDL_PushEvent(&close));
    assert(sa_draw_wait_event(-1) == 2); // EVENT_CLOSE
    assert(sa_draw_event_window_id() == id && sa_draw_window_id(win) == id);
    assert(strcmp(snapshot, "\xe4\xbd\xa0\xe5\xa5\xbd") == 0);
    free(snapshot);

    assert(sa_draw_wait_event(10) == 0);
    assert(sa_draw_event_window_id() == 0 && sa_draw_event_x() == 0);
    snapshot = sa_draw_event_text();
    assert(snapshot[0] == '\0');
    free(snapshot);
    assert(sa_draw_close(win));
}

int main(void) {
    SaHandle win = sa_draw_window("Draw 2D", 80, 60);
    SaHandle other = sa_draw_window("Other window", 80, 60);
    assert(win && other);
    check_rendering(win, other);
    check_events(other);
    return 0;
}
'''


@pytest.mark.e2e
@requires_c_compiler
def test_draw_pixels_texture_lifetime_and_event_snapshots() -> None:
    require_sdl3()
    compiler = find_c_compiler()
    assert compiler is not None
    with build_temp("draw-runtime-", "draw-tests") as temp:
        root = Path(temp)
        probe = root / "probe.c"
        exe = probe.with_suffix(".exe")
        probe.write_text("#define SA_ENABLE_DRAW\n" + RUNTIME_HEADER + "\n"
                         + runtime_impl_for({"sa_draw_window"}, {"draw"}) + _PROBE, encoding="utf-8")
        run_c_compiler(compiler, [probe], exe, runtime_features={"draw"})
        result = subprocess.run([str(exe)], cwd=root, env=_software_rendering(), capture_output=True,
                                text=True, encoding="utf-8", timeout=20)
        assert result.returncode == 0, result.stderr
