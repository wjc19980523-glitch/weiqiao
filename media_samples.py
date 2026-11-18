"""Deterministic synthetic fixtures; no user media or network sources."""
from pathlib import Path
import struct
import zlib

def image_sample():
    width,height=400,240;pixels=bytearray([255]*(width*height*3))
    def pixel(x,y,color):
        at=(y*width+x)*3;pixels[at:at+3]=bytes(color)
    for y in range(height):
        for x in range(width):
            if 20<x<130 and 40<y<160:pixel(x,y,(225,45,45))
            if (x-205)**2+(y-100)**2<55**2:pixel(x,y,(35,85,230))
    # A large black 7, deliberately rasterized rather than described in metadata.
    for y in range(50,175):
        for x in range(295,370):
            if y<65 or abs(x-(365-(y-65)*.45))<8:pixel(x,y,(15,15,15))
    def chunk(kind,data):return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)
    raw=b''.join(b'\0'+pixels[y*width*3:(y+1)*width*3] for y in range(height))
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',width,height,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(raw))+chunk(b'IEND',b'')

def voice_sample():return (Path(__file__).parent/'fixtures'/'media-sample.wav').read_bytes()
