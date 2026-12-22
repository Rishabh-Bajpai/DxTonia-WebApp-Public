import os
import subprocess
import cv2
import shutil
from flask import current_app
from werkzeug.utils import secure_filename

class VideoService:
    @staticmethod
    def get_allowed_extensions():
        extensions = current_app.config.get('ALLOWED_VIDEO_EXTENSIONS', ('mp4', 'mov', 'avi', 'm4v'))
        return {str(ext).lower().lstrip('.') for ext in extensions}

    @staticmethod
    def get_allowed_extensions_with_dot():
        return tuple(f'.{ext}' for ext in VideoService.get_allowed_extensions())

    @staticmethod
    def resolve_exiftool_path(base_dir):
        configured_path = current_app.config.get('EXIFTOOL_PATH')
        if configured_path:
            return configured_path

        import sys
        if sys.platform == 'win32':
            return os.path.join(base_dir, 'bin', 'exiftool.exe')
        return shutil.which('exiftool') or os.path.join(base_dir, 'bin', 'exiftool')

    @staticmethod
    def resolve_ffmpeg_path(base_dir):
        configured_path = current_app.config.get('FFMPEG_PATH')
        if configured_path:
            return configured_path

        import sys
        ffmpeg_path = shutil.which('ffmpeg') or shutil.which('ffmpeg.exe')
        if ffmpeg_path:
            return ffmpeg_path

        if sys.platform == 'win32':
            return os.path.join(base_dir, 'bin', 'ffmpeg.exe')
        return os.path.join(base_dir, 'bin', 'ffmpeg')

    @staticmethod
    def allowed_file(filename):
        return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in VideoService.get_allowed_extensions()

    @staticmethod
    def get_upload_size(file):
        if file is None:
            return 0

        content_length = getattr(file, 'content_length', None)
        if content_length not in (None, 0):
            return int(content_length)

        stream = getattr(file, 'stream', None)
        if stream is None:
            return 0

        try:
            current_position = stream.tell()
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(current_position)
            return int(size)
        except (OSError, AttributeError):
            return 0

    @staticmethod
    def get_add_video(username, project_name, file):
        if file and VideoService.allowed_file(file.filename):
            from app.services.project_service import ProjectService
            filename = secure_filename(file.filename)
            if not filename or not VideoService.allowed_file(filename):
                return None
            project_dir = ProjectService.get_project_path(username, project_name)
            video_dir = os.path.join(project_dir, 'videos')
            os.makedirs(video_dir, exist_ok=True)

            save_path = ProjectService._ensure_within_directory(
                video_dir, os.path.join(video_dir, filename), label='Filename'
            )
            file.save(save_path)
            return filename
        return None

    @staticmethod
    def correct_rotation(username, project_name):
        """
        Corrects video rotation using a safe workflow that NEVER modifies originals:
        1. Copy all videos from videos/ to processed_videos/
        2. Extract rotation angles from ORIGINALS (read-only)
        3. Reset metadata on COPIES only
        4. Rotate video frames in COPIES
        """
        # Locate exiftool
        from app.services.project_service import ProjectService
        base_dir = current_app.config['BASE_DIR']
        exiftool_path = VideoService.resolve_exiftool_path(base_dir)

        if not exiftool_path or not os.path.exists(exiftool_path):
            # Try just 'exiftool' as last resort if which didn't find it but it might be in path
            exiftool_path = 'exiftool'

        project_dir = ProjectService.get_project_path(username, project_name)
        video_dir = os.path.join(project_dir, 'videos')
        processed_dir = os.path.join(project_dir, 'processed_videos')
        os.makedirs(processed_dir, exist_ok=True)

        videos = [f for f in os.listdir(video_dir) if VideoService.allowed_file(f)]
        current_app.logger.debug(f"Found {len(videos)} videos in {video_dir}")

        if not videos:
            current_app.logger.warning(f"No videos found in {video_dir}")
            yield "ERROR: No videos found to process."
            return

        yield f"Found {len(videos)} videos to process..."

        # Copy uploaded videos to processed_videos
        current_app.logger.debug("Starting Phase 1: Copying videos")
        yield "Phase 1: Copying videos to processed_videos..."
        for video in videos:
            src_path = os.path.join(video_dir, video)
            dst_path = os.path.join(processed_dir, video)
            current_app.logger.debug(f"Copying {src_path} to {dst_path}")
            shutil.copy2(src_path, dst_path)
            yield f"  - Copied {video}"

        # Read rotation metadata from original files
        yield "Phase 2: Extracting rotation angles from originals..."
        rotation_angles = {}

        for video in videos:
            original_path = os.path.join(video_dir, video)
            try:
                result = subprocess.run(
                    [exiftool_path, original_path, '-rotation'],
                    capture_output=True,
                    text=True
                )
                rotation = 0
                if result.stdout and 'Rotation' in result.stdout:
                    try:
                        rotation = int(result.stdout.split(':')[1].strip())
                    except (ValueError, IndexError):
                        rotation = 0
                rotation_angles[video] = rotation
                yield f"  - {video}: {rotation} degrees"
            except Exception as e:
                yield f"  - ERROR extracting {video}: {str(e)}"
                rotation_angles[video] = 0

        # Clear rotation metadata on working copies
        yield "Phase 3: Resetting rotation metadata on copies..."
        for video in videos:
            if rotation_angles[video] != 0:
                copy_path = os.path.join(processed_dir, video)
                try:
                    subprocess.run(
                        [exiftool_path, copy_path, '-rotation=0', '-overwrite_original'],
                        capture_output=True,
                        text=True
                    )
                    yield f"  - Reset metadata for {video}"
                except Exception as e:
                    yield f"  - ERROR resetting {video}: {str(e)}"

        # Rotate working copies with ffmpeg
        yield "Phase 4: Rotating video frames (using ffmpeg)..."

        # Check for ffmpeg
        ffmpeg_path = VideoService.resolve_ffmpeg_path(base_dir)

        has_ffmpeg = ffmpeg_path and (shutil.which(ffmpeg_path) or os.path.exists(ffmpeg_path))
        if has_ffmpeg:
            yield f"  Using ffmpeg: {ffmpeg_path}"
        else:
            yield "  WARNING: ffmpeg not found, falling back to OpenCV (slower)"

        for video in videos:
            rotation = rotation_angles[video]

            if rotation == 0:
                yield f"  - {video}: No rotation needed"
                continue

            copy_path = os.path.join(processed_dir, video)
            temp_path = os.path.join(processed_dir, f"temp_{video}")

            try:
                yield f"  - {video}: Rotating {rotation} degrees..."

                if has_ffmpeg:
                    # Use ffmpeg for fast rotation
                    success = VideoService._rotate_with_ffmpeg(
                        ffmpeg_path, exiftool_path, copy_path, temp_path, rotation
                    )
                    if success:
                        os.remove(copy_path)
                        os.rename(temp_path, copy_path)
                        yield f"    [OK] Rotated {video} (ffmpeg)"
                        continue
                    else:
                        yield f"    WARNING: ffmpeg unavailable for this clip, falling back to OpenCV..."

                # Fallback: OpenCV per-frame rotation
                frame_count = VideoService._rotate_with_opencv(copy_path, temp_path, rotation)
                if frame_count > 0:
                    os.remove(copy_path)
                    os.rename(temp_path, copy_path)
                    yield f"    [OK] Rotated {video} ({frame_count} frames)"
                else:
                    yield f"  - ERROR: Failed to rotate {video}"

            except Exception as e:
                yield f"  - ERROR processing {video}: {str(e)}"
                if os.path.exists(temp_path):
                    os.remove(temp_path)

    @staticmethod
    def _get_video_bitrate(exiftool_path, video_path):
        """Get video bitrate using exiftool."""
        try:
            result = subprocess.run(
                [exiftool_path, video_path, '-avgbitrate'],
                capture_output=True,
                text=True
            )
            if result.stdout:
                for line in result.stdout.splitlines():
                    if 'Avg Bitrate' in line or 'Average Bitrate' in line:
                        parts = line.split(':')
                        if len(parts) > 1:
                            bitrate_str = parts[1].strip()
                            tokens = bitrate_str.split()
                            bitrate_val = float(tokens[0])
                            unit = tokens[1].lower() if len(tokens) > 1 else 'kbps'
                            if 'mbps' in unit:
                                return f"{int(bitrate_val * 1000)}k"
                            else:
                                return f"{int(bitrate_val)}k"
        except Exception:
            pass
        return '5000k'  # Default bitrate

    @staticmethod
    def _rotate_with_ffmpeg(ffmpeg_path, exiftool_path, input_path, output_path, rotation):
        """Fast rotation using ffmpeg transpose filter."""
        # Determine filter based on rotation
        if rotation == 90:
            vf = 'transpose=1'
        elif rotation == 270:
            vf = 'transpose=2'
        elif rotation == 180:
            vf = 'transpose=1,transpose=1'
        else:
            return False

        # Get bitrate to preserve quality
        bitrate = VideoService._get_video_bitrate(exiftool_path, input_path)

        cmd = [
            ffmpeg_path,
            '-y',
            '-i', input_path,
            '-vf', vf,
            '-c:v', 'libx264',
            '-preset', 'veryfast',
            '-b:v', bitrate,
            '-c:a', 'copy',
            output_path,
        ]

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True)
            return proc.returncode == 0
        except Exception:
            return False

    @staticmethod
    def _rotate_with_opencv(input_path, output_path, rotation):
        """Fallback: OpenCV per-frame rotation (same logic as original)."""
        try:
            cap = cv2.VideoCapture(input_path)
            frame_width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            frame_height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            fps = cap.get(cv2.CAP_PROP_FPS)
            num_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

            # Calculate output dimensions
            if rotation == 90 or rotation == 270:
                output_width = frame_height
                output_height = frame_width
            else:
                output_width = frame_width
                output_height = frame_height

            # Write to output file
            fourcc = cv2.VideoWriter_fourcc(*'mp4v')
            out = cv2.VideoWriter(output_path, fourcc, fps, (output_width, output_height))

            # Process frames
            frame_count = 0
            while True:
                ret, frame = cap.read()
                if not ret:
                    break

                # Apply rotation
                if rotation == 270:
                    rotated_frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
                elif rotation == 90:
                    rotated_frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
                elif rotation == 180:
                    rotated_frame = cv2.rotate(frame, cv2.ROTATE_180)
                else:
                    rotated_frame = frame

                out.write(rotated_frame)
                frame_count += 1

            cap.release()
            out.release()
            return frame_count
        except Exception:
            return 0

    @staticmethod
    def delete_video_all(username, project_name, filename):
        try:
            from app.services.project_service import ProjectService
            safe_filename = ProjectService._validate_single_segment(filename, label='Filename')
            project_dir = ProjectService.get_project_path(username, project_name)

            videos_root = os.path.join(project_dir, 'videos')
            video_path = ProjectService._ensure_within_directory(
                videos_root, os.path.join(videos_root, safe_filename), label='Filename'
            )
            if os.path.exists(video_path):
                os.remove(video_path)

            processed_root = os.path.join(project_dir, 'processed_videos')
            processed_video_path = ProjectService._ensure_within_directory(
                processed_root, os.path.join(processed_root, safe_filename), label='Filename'
            )
            if os.path.exists(processed_video_path):
                os.remove(processed_video_path)

            filename_no_ext = ProjectService._validate_single_segment(
                os.path.splitext(safe_filename)[0], label='Filename'
            )
            openpose_root = os.path.join(project_dir, 'openpose_videos')
            openpose_video_path = ProjectService._ensure_within_directory(
                openpose_root, os.path.join(openpose_root, filename_no_ext + '.avi'), label='Filename'
            )
            if os.path.exists(openpose_video_path):
                os.remove(openpose_video_path)

            import stat
            def on_rm_error(func, path, exc_info):
                # path contains the path of the file that couldn't be removed
                try:
                    os.chmod(path, os.stat(path).st_mode | stat.S_IRWXU)
                    func(path)
                except OSError:
                    pass

            raw_json_root = os.path.join(project_dir, 'data', 'raw_json')
            json_dir = ProjectService._ensure_within_directory(
                raw_json_root, os.path.join(raw_json_root, filename_no_ext), label='Filename'
            )
            if os.path.exists(json_dir):
                shutil.rmtree(json_dir, onerror=on_rm_error)
                if os.path.exists(json_dir):
                    try:
                        os.rmdir(json_dir)
                    except OSError:
                        pass

            # Also try to delete raw_json_backup if it exists
            backup_root = os.path.join(project_dir, 'data', 'raw_json_backup')
            backup_dir = ProjectService._ensure_within_directory(
                backup_root, os.path.join(backup_root, filename_no_ext), label='Filename'
            )
            if os.path.exists(backup_dir):
                shutil.rmtree(backup_dir, onerror=on_rm_error)
                if os.path.exists(backup_dir):
                    try:
                        os.rmdir(backup_dir)
                    except OSError:
                        pass

            return True, f"Deleted {safe_filename} and all associated data."
        except Exception as e:
            return False, f"Error deleting {filename}: {str(e)}"

    @staticmethod
    def extract_frame(video_path, frame_number=0, output_path=None, rotation=0):
        """Extract a single frame from a video file.

        Args:
            video_path: Path to the video file
            frame_number: Frame number to extract (default: 0, first frame)
            output_path: Optional path to save the frame. If None, returns the frame as bytes.
            rotation: Rotation angle in degrees (0, 90, 180, 270) to apply to the frame

        Returns:
            If output_path is provided: True on success, False on failure
            If output_path is None: Frame as JPEG bytes, or None on failure
        """
        try:
            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                return None if output_path is None else False

            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_number)
            ret, frame = cap.read()
            cap.release()

            if not ret:
                return None if output_path is None else False

            # Apply rotation if specified
            if rotation == 90:
                frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
            elif rotation == 180:
                frame = cv2.rotate(frame, cv2.ROTATE_180)
            elif rotation == 270:
                frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)

            if output_path:
                cv2.imwrite(output_path, frame)
                return True
            else:
                _, buffer = cv2.imencode('.jpg', frame)
                return buffer.tobytes()

        except Exception:
            return None if output_path is None else False

    @staticmethod
    def get_video_rotation(video_path):
        """Get rotation metadata from video using exiftool.

        Returns:
            Rotation angle in degrees (0, 90, 180, 270) or 0 if not found/error
        """
        try:
            base_dir = current_app.config['BASE_DIR']
            exiftool_path = VideoService.resolve_exiftool_path(base_dir)

            if not exiftool_path or (not shutil.which(exiftool_path) and not os.path.exists(exiftool_path)):
                exiftool_path = 'exiftool' 

            result = subprocess.run(
                [exiftool_path, video_path, '-rotation'],
                capture_output=True,
                text=True
            )

            if result.stdout and 'Rotation' in result.stdout:
                try:
                    return int(result.stdout.split(':')[1].strip())
                except (ValueError, IndexError):
                    return 0
            return 0
        except Exception:
            return 0

    @staticmethod
    def get_video_info(video_path):
        """Get basic video information."""
        try:
            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                return None

            info = {
                'width': int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                'height': int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
                'fps': cap.get(cv2.CAP_PROP_FPS),
                'frame_count': int(cap.get(cv2.CAP_PROP_FRAME_COUNT)),
            }
            cap.release()
            return info
        except Exception:
            return None
