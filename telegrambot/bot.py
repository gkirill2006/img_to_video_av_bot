import asyncio
import logging
import os
import subprocess
import tempfile
import time
from typing import List, Optional

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton
from PIL import Image, ImageOps

from config import TOKEN
from user_states import VideoStates

# Настройка логирования
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

DEFAULT_PHOTO_DURATION = 1.5
MIN_VIDEO_SECONDS = 8
MAX_VIDEO_SECONDS = 300
TARGET_SIZE = (1080, 1440)


def get_main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🎬 Создать видео из картинок")]],
        resize_keyboard=True,
    )


def get_collect_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="✅ Готово")],
            [KeyboardButton(text="❌ Отменить")],
        ],
        resize_keyboard=True,
    )


def _create_video_from_photos_sync(
    photo_paths: List[str],
    output_path: str,
    duration_per_photo: float,
) -> Optional[str]:
    try:
        processed_paths: List[str] = []
        with tempfile.TemporaryDirectory() as work_dir:
            for idx, photo_path in enumerate(photo_paths):
                try:
                    with Image.open(photo_path) as img:
                        img = ImageOps.exif_transpose(img)
                        if img.mode != "RGB":
                            img = img.convert("RGB")

                        # Crop to fill target size (no white borders)
                        fitted = ImageOps.fit(
                            img,
                            TARGET_SIZE,
                            method=Image.Resampling.LANCZOS,
                            centering=(0.5, 0.5),
                        )

                        processed_path = os.path.join(work_dir, f"frame_{idx:03d}.jpg")
                        fitted.save(processed_path, "JPEG", quality=85)
                        processed_paths.append(processed_path)
                except Exception as exc:
                    logger.warning("Не удалось обработать фото %s: %s", photo_path, exc)

            if not processed_paths:
                logger.error("Не удалось обработать ни одной фотографии")
                return None

            concat_file = os.path.join(work_dir, "inputs.txt")
            with open(concat_file, "w", encoding="utf-8") as file:
                for frame_path in processed_paths:
                    file.write(f"file '{frame_path}'\n")
                    file.write(f"duration {duration_per_photo:.6f}\n")
                file.write(f"file '{processed_paths[-1]}'\n")

            codecs = ["libx264", "mpeg4"]
            for codec in codecs:
                command = [
                    "ffmpeg",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    concat_file,
                    "-r",
                    "24",
                    "-c:v",
                    codec,
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    "-an",
                    output_path,
                ]

                result = subprocess.run(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )

                if result.returncode == 0 and os.path.exists(output_path):
                    return output_path

                logger.error(
                    "FFmpeg завершился с ошибкой (codec=%s, code=%s): %s",
                    codec,
                    result.returncode,
                    (result.stderr or "no stderr").strip(),
                )

            return None

    except Exception as exc:
        logger.exception("Ошибка при создании видео: %s", exc)
        return None


async def create_video_from_photos(
    photo_paths: List[str],
    output_path: str,
    duration_per_photo: float = DEFAULT_PHOTO_DURATION,
) -> Optional[str]:
    photo_count = max(len(photo_paths), 1)
    min_per_photo = MIN_VIDEO_SECONDS / photo_count
    max_per_photo = MAX_VIDEO_SECONDS / photo_count
    duration_per_photo = min(max(duration_per_photo, min_per_photo), max_per_photo)

    return await asyncio.to_thread(
        _create_video_from_photos_sync,
        photo_paths,
        output_path,
        duration_per_photo,
    )


async def download_photos(file_ids: List[str], target_dir: str, bot: Bot) -> List[str]:
    photo_paths: List[str] = []
    for idx, file_id in enumerate(file_ids):
        file = await bot.get_file(file_id)
        ext = os.path.splitext(file.file_path)[1] or ".jpg"
        local_path = os.path.join(target_dir, f"photo_{idx}{ext}")
        await bot.download_file(file.file_path, local_path)
        photo_paths.append(local_path)
    return photo_paths


async def add_photo_to_state(message: types.Message, state: FSMContext) -> None:
    data = await state.get_data()
    photos = data.get("photos", [])
    photos.append(message.photo[-1].file_id)

    media_group_id = message.media_group_id
    last_group_id = data.get("last_media_group_id")
    should_notify = media_group_id is None or media_group_id != last_group_id

    await state.update_data(
        photos=photos,
        last_media_group_id=media_group_id,
        last_photo_at=time.monotonic(),
    )

    if should_notify:
        await message.answer(
            "Фото получены. Можно отправить еще или нажмите «✅ Готово».",
            reply_markup=get_collect_keyboard(),
        )


if not TOKEN:
    raise RuntimeError("Переменная TELEGRAM_BOT_TOKEN не задана")

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
storage = MemoryStorage()
dp = Dispatcher(storage=storage)


@dp.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Привет! Я помогу создать видео из ваших фотографий.\n"
        "Нажмите кнопку ниже и отправьте несколько фото.",
        reply_markup=get_main_keyboard(),
    )


@dp.message(F.text == "🎬 Создать видео из картинок")
async def start_video(message: types.Message, state: FSMContext) -> None:
    await state.set_state(VideoStates.waiting_for_photos)
    await state.set_data({"photos": [], "last_media_group_id": None, "last_photo_at": None})
    await message.answer(
        "Отправьте 2 или больше фотографий.\n"
        "Когда закончите, нажмите «✅ Готово».",
        reply_markup=get_collect_keyboard(),
    )


@dp.message(Command("cancel"))
@dp.message(F.text == "❌ Отменить")
async def cancel(message: types.Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=get_main_keyboard())


@dp.message(StateFilter(None), F.photo)
async def start_with_photo(message: types.Message, state: FSMContext) -> None:
    await state.set_state(VideoStates.waiting_for_photos)
    await state.set_data({"photos": [], "last_media_group_id": None, "last_photo_at": None})
    await add_photo_to_state(message, state)


@dp.message(VideoStates.waiting_for_photos, F.photo)
async def collect_photos(message: types.Message, state: FSMContext) -> None:
    await add_photo_to_state(message, state)


@dp.message(VideoStates.waiting_for_photos, F.text == "✅ Готово")
async def finish_photos(message: types.Message, state: FSMContext) -> None:
    data = await state.get_data()
    photos = data.get("photos", [])
    if len(photos) < 2:
        last_photo_at = data.get("last_photo_at")
        if last_photo_at and time.monotonic() - last_photo_at < 1.0:
            await asyncio.sleep(1.0)
            data = await state.get_data()
            photos = data.get("photos", [])
        if len(photos) < 2:
            await message.answer(
                "Нужно минимум 2 фотографии. Отправьте еще фото или нажмите «❌ Отменить».",
                reply_markup=get_collect_keyboard(),
            )
            return

    await state.set_state(VideoStates.processing)
    await message.answer("🎬 Создаю видео, это может занять немного времени...")

    temp_dir = tempfile.TemporaryDirectory()
    try:
        photo_paths = await download_photos(photos, temp_dir.name, bot)
        output_path = os.path.join(temp_dir.name, "video.mp4")

        video_path = await create_video_from_photos(photo_paths, output_path)
        if not video_path:
            await state.set_state(VideoStates.waiting_for_photos)
            await message.answer(
                "❌ Не удалось создать видео. Попробуйте еще раз или отправьте другие фото.",
                reply_markup=get_collect_keyboard(),
            )
            return

        await message.answer_video(
            video=types.FSInputFile(video_path),
            caption="✅ Видео готово!",
            reply_markup=get_main_keyboard(),
        )
        await state.clear()
    except Exception as exc:
        logger.exception("Ошибка при создании видео: %s", exc)
        await state.set_state(VideoStates.waiting_for_photos)
        await message.answer(
            "❌ Ошибка при создании видео. Попробуйте еще раз.",
            reply_markup=get_collect_keyboard(),
        )
    finally:
        temp_dir.cleanup()


@dp.message(VideoStates.waiting_for_photos)
async def waiting_other_messages(message: types.Message) -> None:
    await message.answer(
        "Отправьте фотографии или нажмите «✅ Готово».",
        reply_markup=get_collect_keyboard(),
    )


@dp.message(VideoStates.processing)
async def processing_messages(message: types.Message) -> None:
    await message.answer("🎬 Видео создается, пожалуйста, подождите...")


@dp.message(F.text)
async def fallback(message: types.Message) -> None:
    await message.answer(
        "Нажмите «🎬 Создать видео из картинок», чтобы начать.",
        reply_markup=get_main_keyboard(),
    )


async def main() -> None:
    logger.info("Запуск бота...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
