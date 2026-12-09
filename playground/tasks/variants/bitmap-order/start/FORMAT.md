Encode each row of eight flags as one lowercase two-digit hex byte in packet.hex. MSB-first puts the first flag in bit 7. LSB-first puts it in bit 0. Swap-nibbles exchanges the two four-bit groups after MSB-first encoding.
Allowed conventions: MSB-first, swap-nibbles, LSB-first.
End each output line with a newline.
