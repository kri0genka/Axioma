// Программа-пустышка с крошечным окном (свёрнутым в панель задач).
// Axioma копирует её под именем exe нужной игры и передаёт название игры в аргументах.
#include <windows.h>

static const char *g_title = "Axioma";

static LRESULT CALLBACK WndProc(HWND h, UINT m, WPARAM w, LPARAM l) {
    if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
    if (m == WM_PAINT) {
        PAINTSTRUCT ps; HDC dc = BeginPaint(h, &ps);
        TextOutA(dc, 12, 12, g_title, lstrlenA(g_title));
        EndPaint(h, &ps); return 0;
    }
    return DefWindowProcA(h, m, w, l);
}

int WINAPI WinMain(HINSTANCE hi, HINSTANCE hp, LPSTR cmd, int show) {
    if (cmd && cmd[0] != '\0') {
        while (*cmd == ' ' || *cmd == '"') cmd++;
        int len = lstrlenA(cmd);
        while (len > 0 && (cmd[len - 1] == ' ' || cmd[len - 1] == '"')) {
            cmd[--len] = '\0';
        }
        if (len > 0) g_title = cmd;
    }
    WNDCLASSA wc; ZeroMemory(&wc, sizeof(wc));
    wc.lpfnWndProc = WndProc; wc.hInstance = hi; wc.lpszClassName = "AxiomaStub";
    wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1); wc.hCursor = LoadCursor(NULL, IDC_ARROW);
    RegisterClassA(&wc);
    HWND h = CreateWindowExA(0, wc.lpszClassName, g_title, WS_OVERLAPPEDWINDOW,
                             CW_USEDEFAULT, CW_USEDEFAULT, 360, 120, NULL, NULL, hi, NULL);
    ShowWindow(h, SW_SHOWMINNOACTIVE);
    MSG msg;
    while (GetMessageA(&msg, NULL, 0, 0) > 0) { TranslateMessage(&msg); DispatchMessageA(&msg); }
    return 0;
}