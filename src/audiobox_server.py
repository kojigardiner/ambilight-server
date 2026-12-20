import AmbilightServer
import proto.ambilight_pb2 as ambilight_pb2
import numpy as np
import cv2
import time
import cv2

FPS = 30

GAMMA_R = 3.0               # gamma to use for color channels (see: https://drive.google.com/file/d/1v7AEu2hqfFiiNiP1ngT0oPzDP944fT0s/view?usp=sharing)
GAMMA_G = 3.3
GAMMA_B = 4.0
JPEG_GAMMA = 2.2

LUT_R = (((np.arange(256)/255) ** (GAMMA_R / JPEG_GAMMA)) * 255).astype('uint8')
LUT_G = (((np.arange(256)/255) ** (GAMMA_G / JPEG_GAMMA)) * 255).astype('uint8')
LUT_B = (((np.arange(256)/255) ** (GAMMA_B / JPEG_GAMMA)) * 255).astype('uint8')

GRID_W = 16
GRID_H = 16

def grid_to_idx(x, y, start_top_left=False):
  # // Coordinate system starts with (0, 0) at the bottom left corner of grid.
  # // Assumes a serpentine grid with the first pixel at the bottom left corner.
  # // Even rows increment left->right, odd rows increment right->left.

  # // TODO: add support for non-serpentine and non-bottom-left-first-pixel orientations.
  
  idx = 0

  if x >= GRID_W or y >= GRID_H:  # // we are outside the grid
    return -1

  if start_top_left:
    y = GRID_H - 1 - y

  if y % 2 == 0:
    idx = GRID_W * y + x
  else:
    idx = GRID_W * y + (GRID_W - x - 1)

  return idx

def apply_gamma(led_data):
  led_data[:,0] = np.transpose(cv2.LUT(led_data[:,0].astype('uint8'),LUT_R))
  led_data[:,1] = np.transpose(cv2.LUT(led_data[:,1].astype('uint8'),LUT_G))
  led_data[:,2] = np.transpose(cv2.LUT(led_data[:,2].astype('uint8'),LUT_B))
  
  return led_data

def audiobox_image(server):
  # im = cv2.imread("/Users/koji/Downloads/face2.jpg")
  # im = cv2.resize(im, (GRID_H, GRID_W), interpolation=cv2.INTER_NEAREST)
  cap = cv2.VideoCapture("/Users/koji/Downloads/IMG_8414_480p.mov")

  last_time_s = time.perf_counter()
  while (cap.isOpened()):
    ret, im = cap.read()
    if not ret:
      cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
      continue
    im = cv2.resize(im, (GRID_H, GRID_W))

    led_array = np.zeros((256,3),dtype='uint8')
    for r in range(GRID_H):
      for c in range(GRID_W):
        led_array[grid_to_idx(c, r, True), 0] = im[r, c, 2]
        led_array[grid_to_idx(c, r, True), 1] = im[r, c, 1]
        led_array[grid_to_idx(c, r, True), 2] = im[r, c, 0]

    # for i in range(256):
    #   led_array[i, 0] = i
    #   led_array[i, 1] = i
    #   led_array[i, 2] = i

    # print(led_array.shape)

    # led_array[:, 0] = 255
    # led_array[:, 1] = 128
    # led_array[:, 2] = 64

    led_array = apply_gamma(led_array)

    # print(led_array.shape)

    server.send(type=ambilight_pb2.MessageType.DATA, payload=led_array.tobytes())
    time.sleep(1 / FPS - (time.perf_counter() - last_time_s))
    last_time_s = time.perf_counter()
    

if __name__ == '__main__':
    server = AmbilightServer.AmbilightServer()
    server.run()

    audiobox_image(server)
    print('Exiting')

