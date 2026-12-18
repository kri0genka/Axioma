// Эмулятор реально запущенной игры.
// Axioma копирует эту программу под именем exe нужной игры, подменяет метаданные
// файла и запускает с аргументами: --title <название> --icon <путь к .ico> --parent <pid>
// Процесс живёт как настоящее приложение: окно игры с иконкой и заголовком,
// выделенная и используемая память, фоновые потоки (немного CPU), реакция на закрытие.
#include <windows.h>
#include <wchar.h>

static wchar_t g_title[256] = L"Game";
static wchar_t g_icon[1024] = L"";
static HWND g_hwnd = NULL;
static volatile LONG g_run = 1;
static DWORD g_start_tick = 0;
static DWORD g_ram_mb = 180;

static DWORD WINAPI mem_worker(LPVOID p) {
    SIZE_T sz = (SIZE_T)(uintptr_t)p * 1024 * 1024;
    unsigned char *buf = (unsigned char *)VirtualAlloc(NULL, sz, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    if (!buf) return 0;
    SYSTEM_INFO si;
    GetSystemInfo(&si);
    DWORD pg = si.dwPageSize ? si.dwPageSize : 4096;
    // Реально занимаем память: трогаем каждую страницу.
    for (SIZE_T i = 0; i < sz; i += pg) buf[i] = (unsigned char)(i * 31u + 7u);
    while (InterlockedCompareExchange(&g_run, 1, 1)) {
        Sleep(900);
        // Периодически «оживляем» часть страниц, чтобы память была в рабочем наборе.
        for (SIZE_T i = 0; i < sz; i += (SIZE_T)pg * 24) buf[i] ^= 1;
    }
    VirtualFree(buf, 0, MEM_RELEASE);
    return 0;
}

static DWORD WINAPI cpu_worker(LPVOID p) {
    volatile unsigned long long acc = 0x9E3779B97F4A7C15ULL ^ (unsigned long long)(uintptr_t)p;
    while (InterlockedCompareExchange(&g_run, 1, 1)) {
        for (int i = 0; i < 30000; i++) {
            acc = acc * 6364136223846793005ULL + 1442695040888963407ULL;
        }
        Sleep(15 + (DWORD)(acc & 31));
    }
    return 0;
}

// Ждём завершения родителя (Axioma): если он закрылся, эмулятор игры тоже закрывается.
static DWORD WINAPI parent_worker(LPVOID p) {
    HANDLE h = OpenProcess(SYNCHRONIZE, FALSE, (DWORD)(uintptr_t)p);
    if (!h) return 0;
    WaitForSingleObject(h, INFINITE);
    CloseHandle(h);
    if (g_hwnd) PostMessageW(g_hwnd, WM_CLOSE, 0, 0);
    return 0;
}

static const wchar_t *next_arg(const wchar_t **pp) {
    static wchar_t buf[1024];
    const wchar_t *p = *pp;
    while (*p == L' ' || *p == L'\t') p++;
    if (!*p) { *pp = p; return NULL; }
    int n = 0;
    if (*p == L'"') {
        p++;
        while (*p && *p != L'"' && n < 1023) buf[n++] = *p++;
        if (*p == L'"') p++;
    } else {
        while (*p && *p != L' ' && *p != L'\t' && n < 1023) buf[n++] = *p++;
    }
    buf[n] = 0;
    *pp = p;
    return buf;
}

static LRESULT CALLBACK WndProc(HWND h, UINT m, WPARAM w, LPARAM l) {
    switch (m) {
    case WM_ERASEBKGND:
        return 1;
    case WM_PAINT: {
        PAINTSTRUCT ps;
        HDC dc = BeginPaint(h, &ps);
        RECT rc;
        GetClientRect(h, &rc);
        int W = rc.right, H = rc.bottom;
        HBRUSH bg = CreateSolidBrush(RGB(16, 18, 22));
        FillRect(dc, &rc, bg);
        DeleteObject(bg);

        // Верхняя полоса и аккуратный «экран загрузки» игры.
        HBRUSH top = CreateSolidBrush(RGB(24, 27, 34));
        RECT bar = { 0, 0, W, 44 };
        FillRect(dc, &bar, top);
        DeleteObject(top);

        wchar_t exe[128] = L"";
        GetWindowTextW(h, exe, 128);
        HBRUSH accent = CreateSolidBrush(RGB(61, 220, 151));
        RECT dot = { 18, 17, 28, 27 };
        FillRect(dc, &dot, accent);
        DeleteObject(accent);

        SetBkMode(dc, TRANSPARENT);
        SetTextColor(dc, RGB(244, 245, 247));
        HFONT f_big = CreateFontW(-34, 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, DEFAULT_CHARSET,
                                  OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
                                  DEFAULT_PITCH | FF_SWISS, L"Segoe UI");
        HFONT f_small = CreateFontW(-16, 0, 0, 0, FW_NORMAL, 0, 0, 0, DEFAULT_CHARSET,
                                    OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
                                    DEFAULT_PITCH | FF_SWISS, L"Segoe UI");

        HFONT old = (HFONT)SelectObject(dc, f_big);
        RECT t = rc;
        t.top = H / 2 - 58;
        DrawTextW(dc, g_title, -1, &t, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS);

        SelectObject(dc, f_small);
        SetTextColor(dc, RGB(61, 220, 151));
        DWORD sec = (GetTickCount() - g_start_tick) / 1000;
        wchar_t line[256];
        wsprintfW(line, L"Запущено  •  %u:%02u", (unsigned)(sec / 60), (unsigned)(sec % 60));

        RECT bar2 = { 30, 0, W - 30, 44 };
        DrawTextW(dc, line, -1, &bar2, DT_LEFT | DT_VCENTER | DT_SINGLELINE);

        SetTextColor(dc, RGB(150, 156, 168));
        RECT sub = rc;
        sub.top = H / 2 + 2;
        wchar_t sub_line[256];
        wsprintfW(sub_line, L"Процесс игры работает  •  %u МБ памяти", (unsigned)g_ram_mb);
        DrawTextW(dc, sub_line, -1, &sub, DT_CENTER | DT_TOP | DT_SINGLELINE | DT_END_ELLIPSIS);

        SelectObject(dc, old);
        DeleteObject(f_big);
        DeleteObject(f_small);
        EndPaint(h, &ps);
        return 0;
    }
    case WM_TIMER:
        InvalidateRect(h, NULL, FALSE);
        return 0;
    case WM_DESTROY:
        InterlockedExchange(&g_run, 0);
        KillTimer(h, 1);
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(h, m, w, l);
}

int WINAPI WinMain(HINSTANCE hi, HINSTANCE hp, LPSTR cmd, int show) {
    (void)hp; (void)cmd; (void)show;
    unsigned long long hsh = 1469598103934665603ULL;

    const wchar_t *p = GetCommandLineW();
    const wchar_t *a = next_arg(&p); // имя программы
    DWORD parent_pid = 0;
    while ((a = next_arg(&p)) != NULL) {
        if (lstrcmpiW(a, L"--title") == 0) {
            const wchar_t *v = next_arg(&p);
            if (v) { lstrcpynW(g_title, v, 256); }
        } else if (lstrcmpiW(a, L"--icon") == 0) {
            const wchar_t *v = next_arg(&p);
            if (v) { lstrcpynW(g_icon, v, 1024); }
        } else if (lstrcmpiW(a, L"--parent") == 0) {
            const wchar_t *v = next_arg(&p);
            if (v) parent_pid = (DWORD)wcstoul(v, NULL, 10);
        }
    }

    for (const wchar_t *c = g_title; *c; c++) {
        hsh ^= (unsigned)(*c);
        hsh *= 1099511628211ULL;
    }
    g_ram_mb = 140 + (DWORD)(hsh % 140); // 140–279 МБ «занятой» памяти
    g_start_tick = GetTickCount();

    HICON big_icon = NULL, small_icon = NULL;
    if (g_icon[0]) {
        big_icon = (HICON)LoadImageW(NULL, g_icon, IMAGE_ICON, 0, 0, LR_LOADFROMFILE);
        small_icon = (HICON)LoadImageW(NULL, g_icon, IMAGE_ICON, 16, 16, LR_LOADFROMFILE);
    }
    if (!big_icon) big_icon = LoadIconW(NULL, MAKEINTRESOURCEW(32512));
    if (!small_icon) small_icon = LoadIconW(NULL, MAKEINTRESOURCEW(32512));

    WNDCLASSEXW wc;
    ZeroMemory(&wc, sizeof(wc));
    wc.cbSize = sizeof(wc);
    wc.lpfnWndProc = WndProc;
    wc.hInstance = hi;
    wc.lpszClassName = L"AxiomaGameWindow";
    wc.hIcon = big_icon;
    wc.hIconSm = small_icon;
    wc.hCursor = LoadCursorW(NULL, MAKEINTRESOURCEW(32512));
    wc.hbrBackground = NULL;
    RegisterClassExW(&wc);

    int W = 960, H = 540;
    int sW = GetSystemMetrics(SM_CXSCREEN), sH = GetSystemMetrics(SM_CYSCREEN);
    int x = (sW - W) / 2, y = (sH - H) / 2;
    g_hwnd = CreateWindowExW(WS_EX_APPWINDOW, wc.lpszClassName, g_title, WS_OVERLAPPEDWINDOW,
                             x, y, W, H, NULL, NULL, hi, NULL);
    if (!g_hwnd) return 1;
    ShowWindow(g_hwnd, SW_SHOWNORMAL);
    UpdateWindow(g_hwnd);
    SetTimer(g_hwnd, 1, 1000, NULL);

    SetPriorityClass(GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS);

    HANDLE th;
    th = CreateThread(NULL, 0, mem_worker, (LPVOID)(uintptr_t)g_ram_mb, 0, NULL);
    if (th) CloseHandle(th);
    th = CreateThread(NULL, 0, cpu_worker, (LPVOID)1, 0, NULL);
    if (th) CloseHandle(th);
    th = CreateThread(NULL, 0, cpu_worker, (LPVOID)2, 0, NULL);
    if (th) CloseHandle(th);
    if (parent_pid) {
        th = CreateThread(NULL, 0, parent_worker, (LPVOID)(uintptr_t)parent_pid, 0, NULL);
        if (th) CloseHandle(th);
    }

    MSG msg;
    while (GetMessageW(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
    InterlockedExchange(&g_run, 0);
    return 0;
}
