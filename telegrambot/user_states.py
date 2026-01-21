from aiogram.fsm.state import State, StatesGroup


class VideoStates(StatesGroup):
    waiting_for_photos = State()
    processing = State()
