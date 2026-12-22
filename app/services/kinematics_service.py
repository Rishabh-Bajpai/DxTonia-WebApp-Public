import os
import subprocess
import json
import numpy as np
from flask import current_app
from glob import glob

class KinematicsService:
    @staticmethod
    def extract_keypoints(username, project_name):
        import sys
        from app.services.project_service import ProjectService
        openpose_dirs = list(current_app.config.get('OPENPOSE_SEARCH_DIRS', ()))
        if not openpose_dirs:
            base_dir = current_app.config['BASE_DIR']
            openpose_dirs = [
                 os.path.join(base_dir, 'openpose_src', 'openpose'),
                 os.path.join(base_dir, 'openpose')
            ]
        
        openpose_dir = openpose_dirs[0] # Default fallback dir
        exe_path = None
        
        for d in openpose_dirs:
            if sys.platform == 'win32':
                p = os.path.join(d, 'build', 'x64', 'Release', 'OpenPoseDemo.exe')
            else:
                p = os.path.join(d, 'build', 'examples', 'openpose', 'openpose.bin')
            
            if os.path.exists(p):
                openpose_dir = d
                exe_path = p
                break
        
        if not exe_path:
            # Fallback to just 'openpose.bin' if it's in the path
            if sys.platform != 'win32':
                exe_path = 'openpose.bin'
            else:
                yield f"ERROR: OpenPose not found. Please check your OpenPose installation path. Tried: {openpose_dirs}"
                return
        
        # Ensure openpose_dir is a string for os.chdir
        if openpose_dir is None:
             openpose_dir = openpose_dirs[0]
        
        # Final safety check for exe_path
        final_exe_path: str = exe_path
        final_openpose_dir: str = openpose_dir
        
        project_dir = ProjectService.get_project_path(username, project_name)
        video_dir = os.path.join(project_dir, 'processed_videos')  # Use processed videos
        data_dir = os.path.join(project_dir, 'data')
        
        # Check if processed_videos exists
        if not os.path.exists(video_dir):
            yield "ERROR: No processed videos found. Run rotation correction first."
            return
        
        # Ensure data directories exist
        raw_json_dir = os.path.join(data_dir, 'raw_json')
        processed_video_dir = os.path.join(project_dir, 'openpose_videos')
        os.makedirs(raw_json_dir, exist_ok=True)
        os.makedirs(processed_video_dir, exist_ok=True)
        
        videos = [f for f in os.listdir(video_dir) if f.lower().endswith(tuple(f'.{ext}' for ext in current_app.config.get('ALLOWED_VIDEO_EXTENSIONS', ('mp4', 'mov', 'avi', 'm4v'))))]
        current_app.logger.debug(f"Found {len(videos)} videos in {video_dir} for OpenPose")
        
        yield f"Found {len(videos)} videos to process..."
        
        # Change working directory to openpose root so it finds models
        try:
            current_app.logger.debug(f"Running OpenPose from directory {final_openpose_dir}")
            
            for video in videos:
                video_name = os.path.splitext(video)[0]
                video_path = os.path.join(video_dir, video)
                current_app.logger.debug(f"Processing video: {video_path}")
                json_out_dir = os.path.join(raw_json_dir, video_name)
                # Force .avi extension for OpenPose output if needed (OpenPose is picky about extensions)
                # On Windows .avi is common, on Linux .mp4 or .avi both work but we'll stick to .avi for consistency
                # as the rest of the app might expect it
                video_out_path = os.path.join(processed_video_dir, video_name + '.avi')
                
                os.makedirs(json_out_dir, exist_ok=True)
                
                cmd = [
                    final_exe_path,
                    "--part_candidates",
                    "--video", video_path,
                    "--write_video", video_out_path,
                    "--write_json", json_out_dir,
                    "--display", "0"
                ]
                
                yield f"Running OpenPose for {video}..."
                process = subprocess.Popen(cmd, cwd=final_openpose_dir)
                process.wait()
                
                if process.returncode == 0:
                    yield f"  - Completed {video}"
                else:
                    yield f"  - Failed {video} with code {process.returncode}"
                    
        except Exception as e:
            yield f"Error executing OpenPose: {str(e)}"

    @staticmethod
    def track_person(username, project_name):
        from app.services.project_service import ProjectService
        project_dir = ProjectService.get_project_path(username, project_name)
        data_dir = os.path.join(project_dir, 'data')
        raw_json_dir = os.path.join(data_dir, 'raw_json')
        
        if not os.path.exists(raw_json_dir):
            yield "ERROR: No raw JSON data found. Run keypoint extraction first."
            return

        videos_dirs = [d for d in os.listdir(raw_json_dir) if os.path.isdir(os.path.join(raw_json_dir, d))]
        yield f"Found {len(videos_dirs)} videos to track..."
        
        for video_name in videos_dirs:
            yield f"Tracking person for {video_name}..."
            video_json_path = os.path.join(raw_json_dir, video_name)
            try:
                KinematicsService._set_person_id(video_json_path)
                yield f"  - Tracking completed for {video_name}"
            except Exception as e:
                yield f"ERROR: Error tracking {video_name}: {str(e)}"

    @staticmethod
    def smooth_tracks(username, project_name):
        from app.services.project_service import ProjectService
        project_dir = ProjectService.get_project_path(username, project_name)
        data_dir = os.path.join(project_dir, 'data')
        raw_json_dir = os.path.join(data_dir, 'raw_json')
        raw_backup_dir = os.path.join(data_dir, 'raw_json_backup')  # Backup for pre-smoothing comparison
        
        if not os.path.exists(raw_json_dir):
            yield "ERROR: No tracking data found."
            return

        videos_dirs = [d for d in os.listdir(raw_json_dir) if os.path.isdir(os.path.join(raw_json_dir, d))]
        
        for video_name in videos_dirs:
            yield f"Smoothing tracks for {video_name}..."
            video_json_path = os.path.join(raw_json_dir, video_name)
            backup_path = os.path.join(raw_backup_dir, video_name)
            
            try:
                # Backup raw data before smoothing (only if backup doesn't exist)
                if not os.path.exists(backup_path):
                    import shutil
                    os.makedirs(raw_backup_dir, exist_ok=True)
                    shutil.copytree(video_json_path, backup_path)
                    yield f"  - Backed up raw data for {video_name}"
                
                KinematicsService._interpolate_full(video_json_path)
                yield f"  - Smoothing completed for {video_name}"
            except Exception as e:
                yield f"ERROR: Error smoothing {video_name}: {str(e)}"

    @staticmethod
    def _set_person_id(json_src):
        file_names = sorted([f for f in os.listdir(json_src) if f.endswith('json') and not f.startswith('.')])
        if not file_names:
            return

        # Load first frame
        first_frame_path = os.path.join(json_src, file_names[0])
        with open(first_frame_path, 'r') as f:
            jsons = [json.load(f)]
            
        # Initialize IDs
        for idx, p in enumerate(jsons[0]['people']):
            p['person_id'] = idx
            
        with open(first_frame_path, 'w') as f:
            json.dump(jsons[0], f)
            
        # Process subsequent frames
        for i in range(1, len(file_names)):
            current_path = os.path.join(json_src, file_names[i])
            with open(current_path, 'r') as f:
                jsons.append(json.load(f))
                
            people = jsons[i]['people']
            prevs = []
            
            # Look back up to 5 frames
            for j in range(max(0, i-5), i):
                if j < len(jsons):
                    for p in jsons[j]['people']:
                        prevs.append(p)
                        
            KinematicsService._match_frames(people, prevs)
            
            with open(current_path, 'w') as f:
                json.dump(jsons[i], f)
                
    @staticmethod
    def _match_frames(ps, prevs):
        found = {}
        for p in ps:
            new_id, d_new = KinematicsService._find_closest(p, prevs)
            if new_id in found:
                p_old, d_old = found[new_id]
                generated_id = KinematicsService._gen_id(prevs + [v[0] for v in found.values()])
                if d_old < d_new:
                    new_id = generated_id
                else:
                    p_old['person_id'] = generated_id
                    found[generated_id] = (p_old, d_old)
            p['person_id'] = new_id
            found[new_id] = (p, d_new)

    @staticmethod
    def _find_closest(p, prevs):
        if not prevs:
             return 0, 0
             
        ids = set([pi.get('person_id', 0) for pi in prevs])
        id_weights = {i: [] for i in ids}
        
        for pi in prevs:
            d = KinematicsService._distance(p, pi)
            pid = pi.get('person_id', 0)
            id_weights[pid].append(d)
            
        avg_weights = {}
        for i in ids:
            valid_weights = [w for w in id_weights[i] if not np.isnan(w)]
            if valid_weights:
                avg_weights[i] = np.mean(valid_weights)
            else:
                avg_weights[i] = float('inf')
                
        if avg_weights:
            selected_id = min(avg_weights, key=avg_weights.get)
            selected_weight = avg_weights[selected_id]
            if selected_weight == float('inf'):
                 selected_id = 0
                 selected_weight = 0
        else:
            selected_id = 0
            selected_weight = 0
            
        return selected_id, selected_weight

    @staticmethod
    def _distance(p1, p2):
        x1, y1 = KinematicsService._center_of_mass(p1)
        x2, y2 = KinematicsService._center_of_mass(p2)
        
        if np.isnan(x1) or np.isnan(x2) or np.isnan(y1) or np.isnan(y2):
            return np.nan
        return np.sqrt((x1-x2)**2 + (y1-y2)**2)

    @staticmethod
    def _center_of_mass(p):
        k = np.array(p['pose_keypoints_2d'])
        # Extract x, y, confidence
        xs = k[0::3]
        ys = k[1::3]
        cs = k[2::3]
        
        threshold = 0.1
        mask = cs > threshold
        
        if np.any(mask):
            return np.mean(xs[mask]), np.mean(ys[mask])
        else:
            return np.nan, np.nan


    @staticmethod
    def _interpolate_full(json_src):
        # Determine max ID
        max_id = 0
        file_names = sorted([f for f in os.listdir(json_src) if f.endswith('json') and not f.startswith('.')])
        frames = []
        for f in file_names:
            with open(os.path.join(json_src, f), 'r') as file:
                data = json.load(file)
                frames.append(data)
                for p in data['people']:
                    pid = p.get('person_id', 0)
                    if isinstance(pid, list):
                        pid = pid[0] if pid else 0
                    if pid == -1: pid = 0
                    p['person_id'] = pid # Standardize in memory
                    
                    if pid > max_id:
                        max_id = pid
                        
        n_frame = len(frames)
        
        # Iterating per person ID
        for pid in range(max_id + 1):
            # Scan bad frames and interpolate
            # Implementing per-part interpolation (25 parts)
            for part_index in range(25):
                bad_frames = np.zeros((n_frame, 1))
                frames_values = np.zeros((n_frame, 3))
                
                # Collect data
                for i in range(n_frame):
                    coor = None
                    for p in frames[i]['people']:
                        if p.get('person_id') == pid:
                            coor = p['pose_keypoints_2d']
                            break
                    
                    if coor:
                        x = coor[part_index*3]
                        y = coor[part_index*3+1]
                        c = coor[part_index*3+2]
                        
                        # Check if bad frame (zero coordinates)
                        if x == 0 and y == 0:
                            bad_frames[i] = 1
                        
                        frames_values[i] = [x, y, c]
                    else:
                        bad_frames[i] = 1 # Person missing in frame
                
                # Compute weights
                back_index = KinematicsService._compute_back_index(bad_frames, n_frame)
                back_weights = KinematicsService._compute_back_weights(back_index, n_frame)
                forward_index = KinematicsService._compute_forward_index(bad_frames, n_frame)
                forward_weights = KinematicsService._compute_forward_weights(forward_index, n_frame)
                
                # Interpolate
                frames_values_new = np.copy(frames_values)
                for i in range(n_frame):
                    w_sum = back_weights[i] + forward_weights[i]
                    if w_sum > 0:
                         bi = int(back_index[i][0])
                         fi = int(forward_index[i][0])
                         frames_values_new[i] = (frames_values[bi] * forward_weights[i] + frames_values[fi] * back_weights[i]) / w_sum
                
                # Update frames in memory
                for i in range(n_frame):
                    for p in frames[i]['people']:
                        if p.get('person_id') == pid:
                            coor = p['pose_keypoints_2d']
                            # Update coordinate
                            coor[part_index*3] = frames_values_new[i][0]
                            coor[part_index*3+1] = frames_values_new[i][1]
                            coor[part_index*3+2] = frames_values_new[i][2]
                            p['pose_keypoints_2d'] = coor
                            break
                            
        # Write back to files
        for i, f in enumerate(file_names):
            with open(os.path.join(json_src, f), 'w') as file:
                json.dump(frames[i], file)

    @staticmethod
    def _compute_back_index(bad_frames, n_frame):
        back_index = np.zeros((n_frame, 1))
        last_good = 0
        for i in range(n_frame):
            if bad_frames[i] == 0:
                last_good = i
            back_index[i] = last_good
        return back_index

    @staticmethod
    def _compute_back_weights(back_index, n_frame):
        back_weights = np.zeros((n_frame, 1))
        count = 0
        previous = -1
        for i in range(n_frame):
            if back_index[i] == previous:
                count += 1
            else:
                count = 0
            back_weights[i] = count
            previous = back_index[i]
        return back_weights

    @staticmethod
    def _compute_forward_index(bad_frames, n_frame):
        forward_index = np.zeros((n_frame, 1))
        last_good = n_frame - 1
        for i in range(n_frame):
            idx = n_frame - 1 - i
            if bad_frames[idx] == 0:
                last_good = idx
            forward_index[idx] = last_good
        return forward_index

    @staticmethod
    def _compute_forward_weights(forward_index, n_frame):
        forward_weights = np.zeros((n_frame, 1))
        count = 0
        previous = n_frame
        for i in range(n_frame):
            idx = n_frame - 1 - i
            if forward_index[idx] == previous:
                count += 1
            else:
                count = 0
            forward_weights[idx] = count
            previous = forward_index[idx]
        return forward_weights

    @staticmethod
    def _gen_id(ps):
        ids = [p.get('person_id', 0) for p in ps]
        i = 0
        while i in ids:
            i += 1
        return i
