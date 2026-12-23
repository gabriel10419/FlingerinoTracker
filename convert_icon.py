from PIL import Image
import os

def convert():
    if os.path.exists('assets/app_icon.png'):
        img = Image.open('assets/app_icon.png')
        img.save('assets/app_icon.ico', format='ICO', sizes=[(256, 256)])
        print("Icon converted successfully.")
    else:
        print("Icon file not found.")

if __name__ == "__main__":
    convert()
