import os
import json
import numpy as np
import pandas as pd
import pickle
from flask import current_app

class DystoniaService:
    # Minimum fraction of frames in which the selected subject must actually
    # be present. Below this, analysis is refused instead of silently
    # analyzing all-zero placeholder rows (artificial origin points) that
    # would corrupt normalization and feature statistics.
    MIN_SUBJECT_COVERAGE = 0.5
    MODEL_FILES = ('first_3.pkl', 'second_3.pkl', 'third_3.pkl', 'fourth_3.pkl', 'fifth_3.pkl')
    _severity_predictor_cache = {}

    @staticmethod
    def _get_severity_predictor(model_path, predictor_spec=None):
        if not predictor_spec:
            return None
        module_name, sep, attr_name = str(predictor_spec).strip().partition(':')
        if not sep or not module_name or not attr_name:
            raise ValueError('Invalid severity predictor specification; expected module.path:ClassName')

        import importlib
        module = importlib.import_module(module_name)
        factory = getattr(module, attr_name)

        abs_path = None
        mtime = None
        if model_path and os.path.isfile(model_path):
            abs_path = os.path.abspath(model_path)
            mtime = os.path.getmtime(abs_path)

        cache_key = (str(predictor_spec).strip(), abs_path, mtime)
        predictor = DystoniaService._severity_predictor_cache.get(cache_key)
        if predictor is None:
            predictor = factory(abs_path) if abs_path is not None else factory()
            DystoniaService._severity_predictor_cache.clear()
            DystoniaService._severity_predictor_cache[cache_key] = predictor
        return predictor

    @staticmethod
    def _predict_severity(x_video, y_video, y_pred, severity_model_path, predictor_spec=None):
        if int(y_pred) != 1:
            return 0.0, None
        try:
            predictor = DystoniaService._get_severity_predictor(severity_model_path, predictor_spec)
            if predictor is None:
                return None, (
                    "WARNING: No external severity predictor configured; "
                    "severity reported as Unavailable."
                )
            score = round(float(predictor.predict_from_xy(x_video, y_video)), 2)
            return score, None
        except Exception as exc:
            current_app.logger.warning(f"Severity prediction failed: {exc}")
            return None, f"WARNING: Severity prediction unavailable: {exc}"

    @staticmethod
    def analyze_project(username, project_name):
        from app.services.project_service import ProjectService
        project_dir = ProjectService.get_project_path(username, project_name)
        data_dir = os.path.join(project_dir, 'data')
        raw_json_dir = os.path.join(data_dir, 'raw_json')

        models_dir = current_app.config['HOC_MODEL_DIR']
        severity_model_path = current_app.config.get('SEVERITY_MODEL_PATH')
        severity_predictor = current_app.config.get('SEVERITY_PREDICTOR')

        missing_models = [
            model_file
            for model_file in DystoniaService.MODEL_FILES
            if not os.path.isfile(os.path.join(models_dir, model_file))
        ]
        if missing_models:
            yield (
                f"ERROR: Missing required HOC model files in {models_dir}: "
                f"{', '.join(missing_models)}. Place the weights there or set DXTONIA_HOC_MODEL_DIR."
            )
            return
        
        if not os.path.exists(raw_json_dir):
            yield "ERROR: No data found to analyze."
            return

        videos_dirs = sorted([d for d in os.listdir(raw_json_dir) if os.path.isdir(os.path.join(raw_json_dir, d))])
        
        results = []
        current_app.logger.debug(f"Starting dystonia analysis for project: {project_name}")
        yield f"Found {len(videos_dirs)} videos to analyze..."
        
        # Load patient selection manifest
        manifest = ProjectService.load_patient_selection(username, project_name)
        project_patient_id = manifest.get('project_patient_id') if manifest else None
        video_overrides = manifest.get('video_patients', {}) if manifest else {}

        for video_name in videos_dirs:
            current_app.logger.debug(f"Analyzing video: {video_name}")
            video_json_path = os.path.join(raw_json_dir, video_name)
            
            # Determine which Person ID to analyze for this video
            target_pid = 0 # Baseline default
            
            if video_name in video_overrides:
                target_pid = video_overrides[video_name].get('selected_id', 0)
                current_app.logger.info(f"Using video-specific patient override: ID {target_pid} for {video_name}")
            elif project_patient_id is not None:
                target_pid = project_patient_id
                current_app.logger.info(f"Using project-wide patient selection: ID {target_pid} for {video_name}")
            else:
                current_app.logger.info(f"No manual selection found for {video_name}, defaulting to ID 0")

            try:
                current_app.logger.debug(f"Loading coordinates for {video_name} (Patient ID: {target_pid})")
                x_video, y_video = DystoniaService._load_coordinates(video_json_path, target_id=target_pid)
                if x_video is None:
                    current_app.logger.warning(f"No valid data found for {video_name}")
                    yield f"  - Skipped {video_name} (no valid data)"
                    continue

                current_app.logger.debug(f"Extracting features for {video_name}")
                features = DystoniaService._extract_features(x_video, y_video)
                if features is None:
                     current_app.logger.warning(f"Feature extraction failed for {video_name}")
                     yield f"  - Skipped {video_name} (feature extraction failed)"
                     continue
                     
                current_app.logger.debug(f"Running prediction for {video_name}")
                y_pred = DystoniaService._predict(features, models_dir)

                severity_score, severity_warning = DystoniaService._predict_severity(
                    x_video, y_video, y_pred, severity_model_path, predictor_spec=severity_predictor
                )
                if severity_warning:
                    yield f"  - {severity_warning}"

                severity_value = severity_score if severity_score is not None else 'Unavailable'
                if severity_score == 0.0:
                    severity_label = '0.0'
                elif isinstance(severity_score, float):
                    severity_label = f"{severity_score:.2f}"
                else:
                    severity_label = 'Unavailable'

                status = "Present" if y_pred == 1 else "Not present"
                result_summary = (
                    'Model detected dystonia-related movement patterns in the selected patient.'
                    if y_pred == 1
                    else 'Model did not detect dystonia-related movement patterns in the selected patient.'
                )
                analyzed_at = pd.Timestamp.now().isoformat()
                yield f"  - Video {video_name} (Patient ID {target_pid}): Dystonia {status} (GDRS Severity: {severity_label})"

                results.append({
                    'Project Name': project_name,
                    'Video Name': video_name,
                    'Selected Patient ID': int(target_pid),
                    'Dystonia Detected': 'Yes' if y_pred == 1 else 'No',
                    'GDRS Severity Score': severity_value,
                    'Result Summary': result_summary,
                    'Analysis Timestamp': analyzed_at
                })
                
            except Exception as e:
                yield f"ERROR: Dystonia prediction failed for {video_name}: {str(e)}"
                
        # Save results
        if results:
            df = pd.DataFrame(results)
            csv_path = os.path.join(project_dir, 'dystonia_results.csv')
            ProjectService._atomic_write_text(csv_path, df.to_csv(index=False))
            yield f"Results saved to {csv_path}"
            
            # Send a specific event for results updating on client side
            # We yield a JSON string prefixed with "RESULT:" to handle it in frontend
            yield f"RESULT:{json.dumps(results)}"

    @staticmethod
    def _load_coordinates(json_path, target_id=0):
        # Load all frames just like export_data
        files = sorted([f for f in os.listdir(json_path) if f.endswith('json') and not f.startswith('.')])
        if not files:
            return None, None
            
        # Load all frames to arrays
        n_frames = len(files)
        # BODY_25 has 25 keypoints
        x_video = np.zeros((n_frames, 25))
        y_video = np.zeros((n_frames, 25))
        present = np.zeros(n_frames, dtype=bool)

        for i, f in enumerate(files):
            with open(os.path.join(json_path, f), 'r') as file:
                data = json.load(file)
                # Find the target person ID
                found = False
                for p in data['people']:
                    # Use provided target_id. Fallback to 0 if not specified or person_id missing
                    if p.get('person_id', 0) == target_id:
                        coords = p['pose_keypoints_2d']
                        x_video[i] = coords[0::3]
                        y_video[i] = coords[1::3]
                        found = True
                        break

                # If target not found in this specific frame, try fallback to first person
                # only if target_id was 0 (the default)
                if not found and data['people'] and target_id == 0:
                     coords = data['people'][0]['pose_keypoints_2d']
                     x_video[i] = coords[0::3]
                     y_video[i] = coords[1::3]
                     found = True

                present[i] = found

        if not present.any():
            return None, None

        coverage = float(present.mean())
        if coverage < DystoniaService.MIN_SUBJECT_COVERAGE:
            raise ValueError(
                f'Subject ID {target_id} is present in only {present.sum()}/{n_frames} frames '
                f'({coverage:.0%} coverage, minimum {DystoniaService.MIN_SUBJECT_COVERAGE:.0%}). '
                'Select a different subject or re-run tracking before analyzing.'
            )

        if not bool(present.all()):
            # Linearly interpolate frames where the subject is absent so the
            # remaining zero rows never enter normalization or statistics.
            valid_idx = np.flatnonzero(present)
            all_idx = np.arange(n_frames)
            for col in range(x_video.shape[1]):
                x_video[:, col] = np.interp(all_idx, valid_idx, x_video[valid_idx, col])
                y_video[:, col] = np.interp(all_idx, valid_idx, y_video[valid_idx, col])

        return x_video, y_video

    @staticmethod
    def _extract_features(x_video, y_video):
        # OpenPose BODY_25 indices used by HOCmodel:
        # 10: RKnee, 11: RAnkle, 13: LKnee, 14: LAnkle, 19: LBigToe, 22: RBigToe
        
        try:
            coords = np.zeros((x_video.shape[0], 12))
            # Column mapping from sp.py:
            # 0: x[10], 1: y[10] (RKX, RKY)
            coords[:,0] = x_video[:,10]; coords[:,1] = y_video[:,10]
            # 2: x[13], 3: y[13] (LKX, LKY)
            coords[:,2] = x_video[:,13]; coords[:,3] = y_video[:,13]
            # 4: x[11], 5: y[11] (RAX, RAY)
            coords[:,4] = x_video[:,11]; coords[:,5] = y_video[:,11]
            # 6: x[14], 7: y[14] (LAX, LAY)
            coords[:,6] = x_video[:,14]; coords[:,7] = y_video[:,14]
            # 8: x[22], 9: y[22] (RTX, RTY) 
            coords[:,8] = x_video[:,22]; coords[:,9] = y_video[:,22]
            # 10: x[19], 11: y[19] (LTX, LTY)
            coords[:,10] = x_video[:,19]; coords[:,11] = y_video[:,19]
            
            # Shank length normalization
            # max( max(dist(RKnee, RAnkle)), max(dist(LKnee, LAnkle)) )
            r_shank = np.sqrt((coords[:,0]-coords[:,4])**2 + (coords[:,1]-coords[:,5])**2)
            l_shank = np.sqrt((coords[:,2]-coords[:,6])**2 + (coords[:,3]-coords[:,7])**2)
            shank_length = np.max([np.max(r_shank), np.max(l_shank)])
            
            if shank_length == 0:
                return None
                
            coords = coords / shank_length
            
            feature_mat = np.zeros((69))
            
            # Helper to calculate features
            def calc_feats(base_idx, func):
                feature_mat[base_idx] = func(np.abs(coords[:,9]-coords[:,1])) # R ToeY - KneeY
                feature_mat[base_idx+1] = func(np.abs(coords[:,8]-coords[:,0])) # R ToeX - KneeX
                feature_mat[base_idx+2] = func(np.abs(coords[:,9]-coords[:,5])) # R ToeY - AnkY
                feature_mat[base_idx+3] = func(np.abs(coords[:,8]-coords[:,4])) # R ToeX - AnkX
                feature_mat[base_idx+4] = func(np.abs(coords[:,11]-coords[:,3])) # L ToeY - KneeY
                feature_mat[base_idx+5] = func(np.abs(coords[:,10]-coords[:,2])) # L ToeX - KneeX
                feature_mat[base_idx+6] = func(np.abs(coords[:,11]-coords[:,7])) # L ToeY - AnkY
                feature_mat[base_idx+7] = func(np.abs(coords[:,10]-coords[:,6])) # L ToeX - AnkX
                feature_mat[base_idx+8] = func(np.abs(coords[:,0]-coords[:,2])) # Knee dist X
                feature_mat[base_idx+9] = func(np.abs(coords[:,4]-coords[:,6])) # Ank dist X
                feature_mat[base_idx+10] = func(np.abs(coords[:,8]-coords[:,10])) # Toe dist X

            for i in range(12):
                feature_mat[i] = np.std(coords[:,i])
            calc_feats(12, np.std)
            
            for i in range(23, 35):
                feature_mat[i] = np.min(coords[:, i-23])
            calc_feats(35, np.min)
            
            for i in range(46, 58):
                feature_mat[i] = np.max(coords[:, i-46])
            calc_feats(58, np.max)
            
            return feature_mat
            
        except Exception as e:
            print(e)
            return None

    @staticmethod
    def _predict(features, models_dir):
        # Ensemble of 5 models
        preds = []
        
        # Mapping from sp.py dystonia() function
        # Features are 1-based in sp.py lists, 0-based here.
        # So [23, 16...] becomes [22, 15...]
        
        configs = [
            {'model_file': 'first_3.pkl', 'est_idx': 414}, # 407+7
            {'model_file': 'second_3.pkl', 'est_idx': 546}, # 539+7
            {'model_file': 'third_3.pkl', 'est_idx': 337}, # 330+7
            {'model_file': 'fourth_3.pkl', 'est_idx': 414}, # 407+7
            {'model_file': 'fifth_3.pkl', 'est_idx': 381}, # 374+7
        ]
        
        # Feature subsets from sp.py (converting to 0-based)
        features_subsets = [
            [22, 15, 19, 21, 11, 18, 8, 10, 4, 9, 6, 5, 7, 14, 16, 41, 67, 64, 44, 60, 13, 17, 34, 57, 45, 43, 68, 12, 2, 37, 55, 66, 33, 25, 35, 56, 20, 54],
            [19, 22, 15, 8, 11, 9, 4, 21, 5, 64, 41, 16, 10, 60, 6, 7, 37, 14, 18, 12, 34, 13, 56, 55, 58, 33, 57, 17, 62, 67, 35, 39, 0, 32, 43, 30, 20, 54, 28, 66, 68, 2, 45, 38, 53, 44, 61, 1, 48, 31],
            [15, 19, 10, 7, 9, 21, 11, 18, 22, 14, 16, 5, 8, 41, 12, 64, 60, 17, 55, 4, 6, 37, 43, 20, 68, 32, 44, 51, 67, 62, 34],
            [19, 15, 22, 11, 21, 9, 10, 5, 6, 8, 37, 16, 4, 64, 14, 18, 41, 60, 7, 13, 17, 12, 32, 57, 44, 34, 68, 67, 53, 45, 55, 54, 56, 48, 58, 28, 62, 30],
            [22, 19, 15, 11, 21, 8, 4, 10, 6, 18, 16, 7, 5, 14, 9, 17, 64, 41, 13, 2, 37, 60, 12, 57, 56, 45, 20, 67, 44, 34, 66, 33, 28, 68, 43]
        ]
        
        for i, config in enumerate(configs):
            try:
                subset = features_subsets[i]
                X_subset = features[subset].reshape(1, -1)
                
                with open(os.path.join(models_dir, config['model_file']), 'rb') as f:
                    estimators = pickle.load(f)
                    best_est = estimators[config['est_idx']]
                    pred = best_est.predict(X_subset)[0]
                    preds.append(pred)
            except Exception as e:
                raise RuntimeError(f"Failed to run dystonia model {config['model_file']}: {e}") from e
                
        y_pred = np.median(preds)
        return y_pred

    @staticmethod
    def build_results_pdf(project_name, results):
        import io
        import textwrap
        from datetime import datetime, timezone
        from matplotlib.backends.backend_pdf import PdfPages
        from matplotlib.figure import Figure

        buffer = io.BytesIO()
        generated_at = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        rows = list(results or [])
        rows_per_page = 12
        pages = [rows[i:i + rows_per_page] for i in range(0, len(rows), rows_per_page)] or [[]]

        with PdfPages(buffer) as pdf:
            for page_index, page_rows in enumerate(pages, start=1):
                fig = Figure(figsize=(11, 8.5))
                ax = fig.add_subplot(111)
                ax.axis('off')

                fig.text(
                    0.05, 0.93,
                    'DxTonia Web - Dystonia Assessment Report',
                    fontsize=16, fontweight='bold', color='#111827',
                )
                fig.text(
                    0.05, 0.895,
                    f'Project: {project_name}   |   Generated: {generated_at}   |   Page {page_index} of {len(pages)}',
                    fontsize=9.5, color='#4B5563',
                )

                if page_rows:
                    table_data = []
                    for item in page_rows:
                        detected = item.get('detected') or 'Unknown'
                        status = 'Present' if detected == 'Yes' else ('Not Present' if detected == 'No' else str(detected))
                        raw_sev = item.get('severity_score')
                        if raw_sev in (None, ''):
                            severity_text = '0.0' if detected == 'No' else 'N/A'
                        else:
                            severity_text = str(raw_sev)
                        analyzed_raw = str(item.get('analyzed_at') or '')
                        analyzed = analyzed_raw[:19].replace('T', ' ') if analyzed_raw else 'Unknown'
                        summary = textwrap.fill(str(item.get('summary') or ''), width=40)
                        table_data.append([
                            str(item.get('video') or ''),
                            str(item.get('patient_id', 0)),
                            status,
                            severity_text,
                            summary,
                            analyzed,
                        ])

                    table = ax.table(
                        cellText=table_data,
                        colLabels=['Video', 'Subject ID', 'Dystonia Detected', 'Severity (GDRS)', 'Summary', 'Analyzed'],
                        colWidths=[0.18, 0.08, 0.13, 0.11, 0.34, 0.16],
                        loc='upper center',
                        cellLoc='left',
                        bbox=[0.0, 0.08, 1.0, 0.78],
                    )
                    table.auto_set_font_size(False)
                    table.set_fontsize(8)
                    for (row_idx, _col_idx), cell in table.get_celld().items():
                        cell.set_edgecolor('#D1D5DB')
                        if row_idx == 0:
                            cell.set_facecolor('#1F2937')
                            cell.set_text_props(color='white', fontweight='bold')
                        elif row_idx % 2 == 0:
                            cell.set_facecolor('#F9FAFB')
                        else:
                            cell.set_facecolor('white')
                else:
                    ax.text(0.5, 0.5, 'No analysis results available.', ha='center', va='center', fontsize=12, color='#6B7280')

                fig.text(
                    0.05, 0.03,
                    'For research and educational reference only - not a certified medical device. Provided as-is without warranties.',
                    fontsize=8, color='#6B7280', style='italic',
                )
                pdf.savefig(fig, bbox_inches='tight')

        return buffer.getvalue()

    @staticmethod
    def export_project_kinematics_csv(username, project_name):
        import csv
        import io
        from app.services.project_service import ProjectService

        project_dir = ProjectService.get_project_path(username, project_name)
        raw_json_dir = os.path.join(project_dir, 'data', 'raw_json')
        if not os.path.isdir(raw_json_dir):
            return None

        video_dirs = sorted(
            d for d in os.listdir(raw_json_dir)
            if os.path.isdir(os.path.join(raw_json_dir, d))
        )
        if not video_dirs:
            return None

        manifest = ProjectService.load_patient_selection(username, project_name)
        project_patient_id = manifest.get('project_patient_id') if manifest else None
        video_overrides = manifest.get('video_patients', {}) if manifest else {}

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            'video_name',
            'subject_id',
            'frame_index',
            'rknee_x', 'rknee_y',
            'lknee_x', 'lknee_y',
            'rankle_x', 'rankle_y',
            'lankle_x', 'lankle_y',
            'rtoe_x', 'rtoe_y',
            'ltoe_x', 'ltoe_y',
        ])

        row_count = 0
        for video_name in video_dirs:
            video_json_path = os.path.join(raw_json_dir, video_name)
            if video_name in video_overrides:
                target_pid = video_overrides[video_name].get('selected_id', 0)
            elif project_patient_id is not None:
                target_pid = project_patient_id
            else:
                target_pid = 0

            try:
                x_video, y_video = DystoniaService._load_coordinates(video_json_path, target_id=target_pid)
            except Exception:
                continue
            if x_video is None or y_video is None:
                continue

            for frame_idx in range(x_video.shape[0]):
                writer.writerow([
                    video_name,
                    int(target_pid),
                    frame_idx,
                    float(x_video[frame_idx, 10]), float(y_video[frame_idx, 10]),
                    float(x_video[frame_idx, 13]), float(y_video[frame_idx, 13]),
                    float(x_video[frame_idx, 11]), float(y_video[frame_idx, 11]),
                    float(x_video[frame_idx, 14]), float(y_video[frame_idx, 14]),
                    float(x_video[frame_idx, 22]), float(y_video[frame_idx, 22]),
                    float(x_video[frame_idx, 19]), float(y_video[frame_idx, 19]),
                ])
                row_count += 1

        if row_count == 0:
            return None
        return output.getvalue()
