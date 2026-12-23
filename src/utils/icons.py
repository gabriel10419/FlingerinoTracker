import win32ui
import win32gui
import win32con
import win32api
from PIL import Image

def extract_icon(exe_path, save_path):
    """
    Extracts the large icon from the specified .exe file and saves it as a PNG.
    """
    try:
        ico_x = win32api.GetSystemMetrics(win32con.SM_CXICON)
        ico_y = win32api.GetSystemMetrics(win32con.SM_CYICON)

        large, small = win32gui.ExtractIconEx(exe_path, 0)
        
        if large:
            hicon = large[0]
            hdc = win32ui.CreateDCFromHandle(win32gui.GetDC(0))
            hbmp = win32ui.CreateBitmap()
            hbmp.CreateCompatibleBitmap(hdc, ico_x, ico_y)
            hdc = hdc.CreateCompatibleDC()
            hdc.SelectObject(hbmp)
            hdc.DrawIcon((0,0), hicon)

            # Convert to PIL Image
            bmpinfo = hbmp.GetInfo()
            bmpstr = hbmp.GetBitmapBits(True)
            img = Image.frombuffer(
                'RGBA',
                (bmpinfo['bmWidth'], bmpinfo['bmHeight']),
                bmpstr, 'raw', 'BGRA', 0, 1
            )
            
            # Save
            img.save(save_path)
            
            # Cleanup
            win32gui.DestroyIcon(hicon)
            if small: win32gui.DestroyIcon(small[0])
            return True
        else:
             # Try other method if standard fails or no icon found
             # For now, return False
            return False

    except Exception as e:
        print(f"Error extracting icon: {e}")
        return False
