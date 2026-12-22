import os
import json
import cv2
import numpy as np
from flask import current_app

class VisualizationService:
    """Service for generating visualizations (skeleton overlays, plots, etc.)"""

    # OpenPose BODY_25 model keypoint indices:
    # 0-Nose, 1-Neck, 2-RShoulder, 3-RElbow, 4-RWrist, 5-LShoulder, 6-LElbow, 7-LWrist
    # 8-MidHip, 9-RHip, 10-RKnee, 11-RAnkle, 12-LHip, 13-LKnee, 14-LAnkle
    # 15-REye, 16-LEye, 17-REar, 18-LEar
    # 19-LBigToe, 20-LSmallToe, 21-LHeel, 22-RBigToe, 23-RSmallToe, 24-RHeel

    POSE_PAIRS = [
        # Head
        (0, 1),    # Nose -> Neck
        (0, 15), (0, 16),  # Nose -> Eyes
        (15, 17), (16, 18),  # Eyes -> Ears
        # Upper body
        (1, 2), (2, 3), (3, 4),  # Right arm: Neck -> RShoulder -> RElbow -> RWrist
        (1, 5), (5, 6), (6, 7),  # Left arm: Neck -> LShoulder -> LElbow -> LWrist
        # Torso
        (1, 8),    # Neck -> MidHip
        (2, 9), (5, 12),  # Shoulders to Hips (optional cross-body lines)
        # Lower body
        (8, 9), (9, 10), (10, 11),   # Right leg: MidHip -> RHip -> RKnee -> RAnkle
        (8, 12), (12, 13), (13, 14), # Left leg: MidHip -> LHip -> LKnee -> LAnkle
        # Feet
        (11, 22), (11, 24),  # RAnkle -> RBigToe, RAnkle -> RHeel
        (14, 19), (14, 21),  # LAnkle -> LBigToe, LAnkle -> LHeel
    ]

    @staticmethod
    def get_min_confidence_threshold():
        return current_app.config.get('TRACKING_MIN_CONFIDENCE_THRESHOLD', 0.5)

    @staticmethod
    def get_min_valid_keypoints():
        return current_app.config.get('TRACKING_MIN_VALID_KEYPOINTS', 20)

    @staticmethod
    def get_gap_detection_window():
        return current_app.config.get('TRACKING_GAP_DETECTION_WINDOW', 10)

    @staticmethod
    def get_video_extensions():
        extensions = current_app.config.get('ALLOWED_VIDEO_EXTENSIONS', ('mp4', 'mov', 'avi', 'm4v'))
        return tuple(f'.{str(ext).lower().lstrip(".")}' for ext in extensions)

    @staticmethod
    def generate_skeleton_frame(username, project_name, video_name, frame_idx=0):
        """Generate a frame with skeleton overlay.

        Args:
            username: The current user
            project_name: Name of the project
            video_name: Name of the video (without extension)
            frame_idx: Frame index to visualize

        Returns:
            JPEG bytes of the frame with skeleton overlay, or None on failure
        """
        try:
            from app.services.project_service import ProjectService
            # Normalize video_name (strip extension if present)
            video_name = ProjectService._validate_single_segment(
                os.path.splitext(video_name)[0], label='Video name'
            )

            project_dir = ProjectService.get_project_path(username, project_name)

            # Find the original video
            video_dir = os.path.join(project_dir, 'videos')
            video_path = None
            for ext in VisualizationService.get_video_extensions():
                test_path = os.path.join(video_dir, video_name + ext)
                if os.path.exists(test_path):
                    video_path = test_path
                    break

            if not video_path:
                return None

            # Load the frame
            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                return None

            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
            ret, frame = cap.read()
            cap.release()

            if not ret:
                return None

            # Load keypoints from JSON
            json_dir = os.path.join(project_dir, 'data', 'raw_json', video_name)
            if not os.path.exists(json_dir):
                # No keypoints extracted yet, return plain frame
                _, buffer = cv2.imencode('.jpg', frame)
                return buffer.tobytes()

            # Find the JSON file for this frame
            json_files = sorted([f for f in os.listdir(json_dir) if f.endswith('.json')])
            if frame_idx >= len(json_files):
                frame_idx = len(json_files) - 1
            if frame_idx < 0:
                frame_idx = 0

            json_path = os.path.join(json_dir, json_files[frame_idx])

            with open(json_path, 'r') as f:
                data = json.load(f)

            # Draw skeleton for each person
            for person in data.get('people', []):
                keypoints = person.get('pose_keypoints_2d', [])
                if len(keypoints) < 75:  # 25 points * 3 values (x, y, confidence)
                    continue

                # Check for OpenPose vs Frame resolution mismatch and scale if necessary
                # OpenPose usually outputs in the resolution it was run on
                # We scale keypoints to the actual frame size loaded
                h, w = frame.shape[:2]

                # Draw connections
                for pair in VisualizationService.POSE_PAIRS:
                    idx1, idx2 = pair
                    x1, y1, c1 = keypoints[idx1*3], keypoints[idx1*3+1], keypoints[idx1*3+2]
                    x2, y2, c2 = keypoints[idx2*3], keypoints[idx2*3+1], keypoints[idx2*3+2]

                    if c1 > 0.05 and c2 > 0.05:  # Lowered threshold for better visibility
                        cv2.line(frame, (int(x1), int(y1)), (int(x2), int(y2)), (0, 255, 0), 2)

                # Draw keypoints
                for i in range(25):
                    x, y, c = keypoints[i*3], keypoints[i*3+1], keypoints[i*3+2]
                    if c > 0.05:
                        cv2.circle(frame, (int(x), int(y)), 4, (0, 0, 255), -1)

            _, buffer = cv2.imencode('.jpg', frame)
            current_app.logger.debug(f"Generated skeleton frame {frame_idx} for {video_name}")
            return buffer.tobytes()

        except Exception as e:
            print(f"Error generating skeleton frame: {e}")
            return None

    @staticmethod
    def get_tracking_quality_report(username, project_name, video_name):
        """Generate a tracking quality report for a video."""
        try:
            from app.services.project_service import ProjectService
            # Normalize video_name (strip extension if present)
            video_name = ProjectService._validate_single_segment(
                os.path.splitext(video_name)[0], label='Video name'
            )

            project_dir = ProjectService.get_project_path(username, project_name)
            json_dir = os.path.join(project_dir, 'data', 'raw_json', video_name)

            if not os.path.exists(json_dir):
                return None

            json_files = sorted([f for f in os.listdir(json_dir) if f.endswith('.json')])
            if not json_files:
                return None

            total_frames = len(json_files)
            person_metrics = {}

            # Single pass over frame JSON files
            for i, json_file in enumerate(json_files):
                json_path = os.path.join(json_dir, json_file)
                with open(json_path, 'r') as f:
                    data = json.load(f)

                for person in data.get('people', []):
                    # Ensure pid is a simple integer to avoid unhashable type errors
                    raw_pid = person.get('person_id', -1)
                    # OpenPose 1.7+ might return a list for person_id if tracking is weird
                    pid = int(raw_pid[0]) if isinstance(raw_pid, (list, tuple)) else int(raw_pid)

                    if pid not in person_metrics:
                        person_metrics[pid] = {
                            'frames_seen_indices': [],
                            'confidence_sum': 0.0,
                            'low_conf_frames': 0
                        }

                    keypoints = person.get('pose_keypoints_2d', [])
                    if len(keypoints) >= 75:
                        person_metrics[pid]['frames_seen_indices'].append(i)
                        
                        # Chunk keypoints into (x, y, c) triplets
                        # Each point is 3 floats: x, y, confidence
                        confidences = [keypoints[j*3+2] for j in range(25)]
                        valid_c = [c for c in confidences if c > 0]
                        
                        if valid_c:
                            avg_c = float(np.mean(valid_c))
                            person_metrics[pid]['confidence_sum'] += avg_c
                            
                            if avg_c < VisualizationService.get_min_confidence_threshold():
                                person_metrics[pid]['low_conf_frames'] += 1

            if not person_metrics:
                return None

            person_reports = []
            for pid, m in person_metrics.items():
                frames_seen = len(m['frames_seen_indices'])
                if frames_seen == 0: continue

                avg_conf = m['confidence_sum'] / frames_seen
                
                # Gap analysis
                gaps = []
                long_gaps = []
                if frames_seen > 1:
                    indices = m['frames_seen_indices']
                    for j in range(len(indices) - 1):
                        gap_len = indices[j+1] - indices[j] - 1
                        if gap_len > 0:
                            gap_info = {
                                'start': indices[j] + 1,
                                'end': indices[j+1] - 1,
                                'length': gap_len
                            }
                            gaps.append(gap_info)
                            if gap_len > VisualizationService.get_gap_detection_window():
                                long_gaps.append(gap_info)

                # Quality Score (0-100)
                conf_factor = min(avg_conf / 1.0, 1.0) * 50  # 50 points for confidence
                coverage_factor = (frames_seen / total_frames) * 50 # 50 points for coverage
                penalty = 1.0 - (min(len(long_gaps) * 0.1, 0.5)) # Up to 50% penalty for gaps
                
                quality_score = int((conf_factor + coverage_factor) * penalty)

                # Status and Recommendations
                recommendations = []
                if avg_conf < 0.3: recommendations.append("Low average confidence. Check lighting/occlusion.")
                if long_gaps: recommendations.append(f"Person lost for {len(long_gaps)} long segments.")
                
                if quality_score < 40: status = 'POOR'
                elif quality_score < 75: status = 'ACCEPTABLE'
                else: status = 'GOOD'

                person_reports.append({
                    'person_id': pid,
                    'frames_seen': frames_seen,
                    'average_confidence': round(float(avg_conf), 3),
                    'quality_score': quality_score,
                    'long_gaps': len(long_gaps),
                    'long_gap_details': long_gaps[:3],
                    'status': status,
                    'recommendations': recommendations or ["Tracking looks good."]
                })

            # Recommend the one with highest quality score
            person_reports.sort(key=lambda x: x['quality_score'], reverse=True)
            recommended = person_reports[0]

            return {
                'video_name': video_name,
                'total_frames': total_frames,
                'persons_detected': person_reports,
                'recommended_patient_id': recommended['person_id'],
                'quality_score': recommended['quality_score'],
                'warnings': recommended['recommendations'] if recommended['status'] != 'GOOD' else []
            }

        except Exception as e:
            current_app.logger.error(f"Error in get_tracking_quality_report: {e}")
            import traceback
            current_app.logger.error(traceback.format_exc())
            return None

    @staticmethod
    def get_gap_analysis_report(username, project_name, video_name):
        """Get detailed gap analysis report efficiently."""
        try:
            report = VisualizationService.get_tracking_quality_report(username, project_name, video_name)
            if not report: return None

            person_gaps = {}
            for p in report['persons_detected']:
                pid = p['person_id']
                # Re-calculate gaps specifically for this person if not fully in report
                # But our report already has long_gaps. Let's just return a summary.
                person_gaps[pid] = {
                    'person_id': pid,
                    'frames_seen': p['frames_seen'],
                    'total_frames': report['total_frames'],
                    'long_gaps': p['long_gaps'],
                    'quality_score': p['quality_score']
                }

            return {
                'video_name': video_name,
                'total_frames': report['total_frames'],
                'person_gaps': person_gaps
            }
        except Exception as e:
            current_app.logger.error(f"Error in gap analysis: {e}")
            return None

    @staticmethod
    def generate_smoothing_plot(username, project_name, video_name, keypoint_idx=0, axis='y'):
        """Generate a matplotlib plot comparing raw and smoothed data."""
        try:
            from app.services.project_service import ProjectService
            import matplotlib
            matplotlib.use('Agg')
            import matplotlib.pyplot as plt
            import io

            # Normalize video_name (strip extension if present)
            video_name = ProjectService._validate_single_segment(
                os.path.splitext(video_name)[0], label='Video name'
            )

            project_dir = ProjectService.get_project_path(username, project_name)
            
            # Load current (potentially smoothed) data
            json_dir = os.path.join(project_dir, 'data', 'raw_json', video_name)
            backup_dir = os.path.join(project_dir, 'data', 'raw_json_backup', video_name)
            
            def get_data(d):
                if not os.path.exists(d): return []
                files = sorted([f for f in os.listdir(d) if f.endswith('.json')])
                vals = []
                for f in files:
                    try:
                        with open(os.path.join(d, f), 'r') as j:
                            data = json.load(j)
                            people = data.get('people', [])
                            if people:
                                # Logic to find the patient (first person or from manifest)
                                # For visual comparison, we usually just want the first person tracked
                                kp = people[0].get('pose_keypoints_2d', [])
                                if len(kp) > keypoint_idx * 3 + 2:
                                    off = 0 if axis == 'x' else 1
                                    val = kp[keypoint_idx * 3 + off]
                                    conf = kp[keypoint_idx * 3 + 2]
                                    vals.append(val if conf > 0 else np.nan)
                                else: vals.append(np.nan)
                            else: vals.append(np.nan)
                    except: vals.append(np.nan)
                return vals

            processed_data = get_data(json_dir)
            raw_data = get_data(backup_dir)

            plt.figure(figsize=(10, 4))
            if raw_data:
                plt.plot(raw_data, label='Original (Raw)', alpha=0.4, color='orange', linestyle='--')
            plt.plot(processed_data, label='Processed (Smoothed)', color='cyan', linewidth=2)
            
            plt.title(f"Smoothing Comparison: KP {keypoint_idx} ({axis.upper()}) - {video_name}")
            plt.xlabel("Frame")
            plt.ylabel("Coordinate (px)")
            plt.legend()
            plt.grid(True, alpha=0.2)
            plt.style.use('dark_background')
            plt.tight_layout()

            buf = io.BytesIO()
            plt.savefig(buf, format='jpg', dpi=100)
            plt.close()
            return buf.getvalue()
        except Exception as e:
            current_app.logger.error(f"Error generating smoothing plot: {e}")
            return None

    @staticmethod
    def get_patient_detection_info(username, project_name, video_name):
        """Efficient patient detection info calculation."""
        try:
            report = VisualizationService.get_tracking_quality_report(username, project_name, video_name)
            if not report: return None

            person_confidence = {}
            for p in report['persons_detected']:
                person_confidence[p['person_id']] = {
                    'person_id': p['person_id'],
                    'frames_tracked': p['frames_seen'],
                    'average_confidence': p['average_confidence'],
                    'total_frames': report['total_frames'],
                    'quality_score': p['quality_score']
                }

            return {
                'detected_patient_id': report['recommended_patient_id'],
                'person_confidence': person_confidence,
                'total_frames': report['total_frames'],
                'recommended_patient': person_confidence.get(report['recommended_patient_id'])
            }
        except Exception as e:
            current_app.logger.error(f"Error in patient detection info: {e}")
            return None

    @staticmethod
    def generate_patient_frame(username, project_name, video_name, frame_idx=0, target_pid=None):
        """Generate a frame showing ONLY the detected patient's skeleton.

        Args:
            username: The current user
            project_name: Name of the project
            video_name: Name of the video (without extension)
            frame_idx: Frame index to visualize
            target_pid: If provided, highlights this specific person ID.
                       If None, uses the selected patient from manifest.

        Returns:
            JPEG bytes of the patient-only frame, or None on failure
        """
        try:
            from app.services.project_service import ProjectService
            # Normalize video_name (strip extension if present)
            video_name = ProjectService._validate_single_segment(
                os.path.splitext(video_name)[0], label='Video name'
            )

            project_dir = ProjectService.get_project_path(username, project_name)

            # Find the original video
            video_dir = os.path.join(project_dir, 'videos')
            video_path = None
            for ext in VisualizationService.get_video_extensions():
                test_path = os.path.join(video_dir, video_name + ext)
                if os.path.exists(test_path):
                    video_path = test_path
                    break

            if not video_path:
                return None

            # Load the frame
            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                return None

            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
            ret, frame = cap.read()
            cap.release()

            if not ret:
                return None

            # Load keypoints from JSON
            json_dir = os.path.join(project_dir, 'data', 'raw_json', video_name)
            if not os.path.exists(json_dir):
                _, buffer = cv2.imencode('.jpg', frame)
                return buffer.tobytes()

            json_files = sorted([f for f in os.listdir(json_dir) if f.endswith('.json')])
            if not json_files:
                _, buffer = cv2.imencode('.jpg', frame)
                return buffer.tobytes()

            if frame_idx >= len(json_files):
                frame_idx = len(json_files) - 1
            if frame_idx < 0:
                frame_idx = 0

            json_path = os.path.join(json_dir, json_files[frame_idx])

            with open(json_path, 'r') as f:
                data = json.load(f)

            people = data.get('people', [])
            if not people:
                _, buffer = cv2.imencode('.jpg', frame)
                return buffer.tobytes()

            # Determine which person ID to highlight
            highlight_id = target_pid
            
            if highlight_id is None:
                # Fall back to manifest or default
                highlight_id = 0  # Default fallback

                manifest = ProjectService.load_patient_selection(username, project_name) or {}
                project_patient = manifest.get('project_patient_id', 0)
                video_patient = manifest.get('video_patients', {}).get(video_name, {})
                highlight_id = video_patient.get('selected_id', project_patient)

            # Find the requested person
            patient = None
            for person in people:
                if person.get('person_id') == highlight_id:
                    patient = person
                    break

            if not patient:
                # If target PID not found in this specific frame, return plain frame or first person
                # For UI selection, it's better to show nothing if not found or first person?
                # Let's show first person as fallback if manifest prompted it, or nothing if target_pid was explicit
                if target_pid is not None:
                     _, buffer = cv2.imencode('.jpg', frame)
                     return buffer.tobytes()
                patient = people[0]
                highlight_id = patient.get('person_id', 0)

            keypoints = patient.get('pose_keypoints_2d', [])

            if len(keypoints) < 75:
                _, buffer = cv2.imencode('.jpg', frame)
                return buffer.tobytes()

            # Draw patient skeleton in bright cyan
            for pair in VisualizationService.POSE_PAIRS:
                idx1, idx2 = pair
                x1, y1, c1 = keypoints[idx1*3], keypoints[idx1*3+1], keypoints[idx1*3+2]
                x2, y2, c2 = keypoints[idx2*3], keypoints[idx2*3+1], keypoints[idx2*3+2]

                if c1 > 0.05 and c2 > 0.05:
                    cv2.line(frame, (int(x1), int(y1)), (int(x2), int(y2)), (255, 255, 0), 4)

            # Draw keypoints in bright magenta
            for i in range(25):
                x, y, c = keypoints[i*3], keypoints[i*3+1], keypoints[i*3+2]
                if c > 0.05:
                    cv2.circle(frame, (int(x), int(y)), 6, (255, 0, 255), -1)

            # Labels
            neck_x, neck_y = int(keypoints[1*3]), int(keypoints[1*3+1])
            if keypoints[1*3+2] > 0.05:
                cv2.putText(frame, f"ID: {highlight_id}", (neck_x - 30, neck_y - 20),
                           cv2.FONT_HERSHEY_SIMPLEX, 1.2, (255, 255, 0), 3)

            _, buffer = cv2.imencode('.jpg', frame)
            return buffer.tobytes()

        except Exception as e:
            current_app.logger.error(f"Error generating patient frame: {e}")
            return None
