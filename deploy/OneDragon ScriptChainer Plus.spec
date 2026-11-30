# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['..\\src\\script_chainer\\win_exe\\launcher.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('../config/project.yml', 'resources/config'),
        ('../config/repository.yml', 'resources/config'),
        # 内置日志规则集（任务级错误 / 卡死打转），首次运行即可加载
        ('../config/rules', 'resources/config/rules'),
        ('../assets', 'resources/assets'),
        ('../src/script_chainer/webui/web', 'script_chainer/webui/web'),
    ],
    hiddenimports=[
        'webview',
        'webview.platforms.edgechromium',
        # 界面里的「选择文件」按钮依赖系统对话框
        'tkinter',
        'tkinter.filedialog',
        'uvicorn.logging',
        'uvicorn.loops',
        'uvicorn.loops.auto',
        'uvicorn.protocols',
        'uvicorn.protocols.http',
        'uvicorn.protocols.http.auto',
        'uvicorn.protocols.websockets',
        'uvicorn.protocols.websockets.auto',
        'uvicorn.lifespan',
        'uvicorn.lifespan.on',
        # 用户 Python 脚本可能用到的电脑操作能力，运行器里没有静态引用，需显式收集
        'pynput',
        'win32clipboard',
        # 系统托盘图标使用 pywin32 的窗口/消息 API
        'win32gui',
        'win32api',
        'win32con',
        'pythoncom',
        'pywintypes',
        'win32event',
        'win32security',
        # 通过任务计划程序 COM 接口以最高权限运行脚本链
        'win32com',
        'win32com.client',
        # 原生标题栏跟随应用内深浅主题
        'script_chainer.win_exe.titlebar',
        'one_dragon.base.controller.pc_clipboard',
        'one_dragon.base.controller.pc_button.pc_button_listener',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='OneDragon ScriptChainer Plus',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    uac_admin=False,
    icon=['..\\assets\\ui\\editor_icon.ico'],
    contents_directory='.runtime',
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='OneDragon ScriptChainer Plus',
)
