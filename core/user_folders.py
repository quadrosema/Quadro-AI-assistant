"""Resolve Windows known folders, including user-configured redirected locations.

API/identifiers: https://learn.microsoft.com/en-us/windows/win32/shell/knownfolderid
https://learn.microsoft.com/en-us/windows/win32/api/shlobj_core/nf-shlobj_core-shgetknownfolderpath
"""
import os
from pathlib import Path

FOLDERS = {
    'desktop': 'B4BFCC3A-DB2C-424C-B029-7FE99A87C641',
    'documents': 'FDD39AD0-238F-46AF-ADB4-6C85480369C7',
    'downloads': '374DE290-123F-4565-9164-39C4925E467B',
    'pictures': '33E28130-4E1E-4676-835A-98395C3BC3BB',
    'music': '4BD8D571-6D19-48D3-BE97-422220080E43',
    'videos': '18989B1D-99B5-455B-841C-AB7C74E4DDFC',
}


def user_folder(name):
    name = name.casefold()
    if os.name != 'nt':
        return Path.home() / name.capitalize()
    import ctypes
    from uuid import UUID

    class GUID(ctypes.Structure):
        _fields_ = [('data1', ctypes.c_uint32), ('data2', ctypes.c_uint16),
                    ('data3', ctypes.c_uint16), ('data4', ctypes.c_ubyte * 8)]

    guid = GUID.from_buffer_copy(UUID(FOLDERS[name]).bytes_le)
    get_path = ctypes.windll.shell32.SHGetKnownFolderPath
    get_path.argtypes = [ctypes.POINTER(GUID), ctypes.c_uint32, ctypes.c_void_p,
                        ctypes.POINTER(ctypes.c_void_p)]
    get_path.restype = ctypes.c_long
    free = ctypes.windll.ole32.CoTaskMemFree
    free.argtypes, free.restype = [ctypes.c_void_p], None
    pointer = ctypes.c_void_p()
    try:
        result = get_path(ctypes.byref(guid), 0, None, ctypes.byref(pointer))
        if result < 0 or not pointer.value:
            raise OSError(f'Could not locate {name}; provide an exact absolute folder path')
        return Path(ctypes.wstring_at(pointer))
    finally:
        if pointer.value:
            free(pointer)
