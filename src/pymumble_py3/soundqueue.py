# -*- coding: utf-8 -*-
import time
from collections import deque
from threading import Lock
from typing import Any

import opuslib_next

from pymumble_py3.pymumble_constants import (
    PYMUMBLE_AUDIO_TYPE_OPUS,
    PYMUMBLE_CLBK_SOUNDRECEIVED,
    PYMUMBLE_READ_BUFFER_SIZE,
    PYMUMBLE_SAMPLERATE,
    PYMUMBLE_SEQUENCE_DURATION,
)


class SoundQueue:
    """
    Per user storage of received audio frames
    Takes care of the decoding of the received audio
    """

    def __init__(self, mumble_object: Any) -> None:
        self.mumble_object = mumble_object

        self.queue = deque()
        self.start_sequence = None
        self.start_time = None

        self.receive_sound = True

        self.lock = Lock()

        # to be sure, create every supported decoders for all users
        # sometime, clients still use a codec for a while after server request another...
        self.decoders = {
            PYMUMBLE_AUDIO_TYPE_OPUS: opuslib_next.Decoder(PYMUMBLE_SAMPLERATE, 1)
        }

    def set_receive_sound(self, value: bool) -> None:
        """Define if received sounds must be kept or discarded in this specific queue (user)"""
        if value:
            self.receive_sound = True
        else:
            self.receive_sound = False

    def add(
        self, audio: bytes, sequence: int, type: int, target: int
    ) -> SoundChunk | None:
        """Add a new audio frame to the queue, after decoding"""
        if not self.receive_sound:
            return None

        self.lock.acquire()

        try:
            pcm = self.decoders[type].decode(audio, PYMUMBLE_READ_BUFFER_SIZE)

            if not self.start_sequence or sequence <= self.start_sequence:
                # New sequence started
                self.start_time = time.time()
                self.start_sequence = sequence
                calculated_time = self.start_time
            else:
                # calculating position in current sequence
                # start_time and start_sequence are assigned together in the
                # branch above; a truthy start_sequence implies start_time is set.
                assert self.start_time is not None
                calculated_time = (
                    self.start_time
                    + (sequence - self.start_sequence) * PYMUMBLE_SEQUENCE_DURATION
                )

            newsound = SoundChunk(
                pcm, sequence, len(pcm), calculated_time, type, target
            )

            if not self.mumble_object.callbacks.get_callback(
                PYMUMBLE_CLBK_SOUNDRECEIVED
            ):
                self.queue.appendleft(newsound)

                if len(self.queue) > 1 and self.queue[0].time < self.queue[1].time:
                    # sort the audio chunk if it came out of order
                    cpt = 0
                    while (
                        cpt < len(self.queue) - 1
                        and self.queue[cpt].time < self.queue[cpt + 1].time
                    ):
                        tmp = self.queue[cpt + 1]
                        self.queue[cpt + 1] = self.queue[cpt]
                        self.queue[cpt] = tmp

            self.lock.release()
            return newsound
        except KeyError:
            self.lock.release()
            self.mumble_object.Log.error(
                "Codec not supported (audio packet type {0})".format(type)
            )
        except Exception as e:
            self.lock.release()
            self.mumble_object.Log.error(
                "error while decoding audio. sequence:{seq}, type:{type}. {error}".format(
                    seq=sequence, type=type, error=str(e)
                )
            )

    def is_sound(self) -> bool:
        """Boolean to check if there is a sound frame in the queue"""
        if len(self.queue) > 0:
            return True
        else:
            return False

    def get_sound(self, duration: float | None = None) -> SoundChunk | None:
        """Return the first sound of the queue and discard it"""
        self.lock.acquire()

        first = self.first_sound()
        if first is None:
            result = None
        elif duration is None or first.duration <= duration:
            result = self.queue.pop()
        else:
            result = first.extract_sound(duration)

        self.lock.release()
        return result

    def first_sound(self) -> SoundChunk | None:
        """Return the first sound of the queue, but keep it"""
        if len(self.queue) > 0:
            return self.queue[-1]
        else:
            return None


class SoundChunk:
    """
    Object that contains the actual audio frame, in PCM format"""

    def __init__(
        self,
        pcm: bytes,
        sequence: int,
        size: int,
        calculated_time: float,
        type: int,
        target: int,
        timestamp: float | None = None,
    ) -> None:
        self.timestamp = (
            timestamp if timestamp is not None else time.time()
        )  # measured time of arrival of the sound
        self.time = calculated_time  # calculated time of arrival of the sound (based on sequence)
        self.pcm = pcm  # audio data
        self.sequence = sequence  # sequence of the packet
        self.size = size  # size
        self.duration = float(size) / 2 / PYMUMBLE_SAMPLERATE  # duration in sec
        self.type = type  # type of the audio (codec)
        self.target = target  # target of the audio

    def extract_sound(self, duration: float) -> SoundChunk:
        """Extract part of the chunk, leaving a valid chunk for the remaining part"""
        size = int(duration * 2 * PYMUMBLE_SAMPLERATE)
        result = SoundChunk(
            self.pcm[:size],
            self.sequence,
            size,
            self.time,
            self.type,
            self.target,
            self.timestamp,
        )

        self.pcm = self.pcm[size:]
        self.duration -= duration
        self.time += duration
        self.size -= size

        return result
