import os
import re
import sys
import asyncio
import configparser
import json
import shutil
import time
import signal
import yaml
from pathlib import Path, PurePath
from datetime import datetime, timedelta
from mutagen import File
from mutagen.mp4 import MP4
from mutagen.easyid3 import EasyID3
from telethon import TelegramClient
from telethon.tl.types import (
	DocumentAttributeAudio,
	DocumentAttributeFilename
)
from telethon.errors import RPCError
import logging
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
import aiofiles
from tqdm.asyncio import tqdm_asyncio

# ======================
# LOGGING CONFIGURATION
# ======================
class JSONFormatter(logging.Formatter):
	def format(self, record):
		log_record = {
			"timestamp": datetime.now().isoformat(),
			"level": record.levelname,
			"message": record.getMessage(),
			"module": record.module,
			"function": record.funcName,
			"line": record.lineno
		}
		return json.dumps(log_record)

def configure_logging(log_file='audiobook_uploader.log'):
	logger = logging.getLogger("audiobook_uploader")
	logger.setLevel(logging.INFO)

	# Expand user home directory if present
	log_file = os.path.expanduser(log_file)
	# Ensure log directory exists
	log_dir = os.path.dirname(log_file)
	if log_dir:
		os.makedirs(log_dir, exist_ok=True)

	file_handler = logging.FileHandler(log_file, encoding='utf-8')
	file_handler.setFormatter(JSONFormatter())

	console_handler = logging.StreamHandler()
	console_formatter = logging.Formatter(
		'%(asctime)s - %(levelname)s - %(message)s',
		datefmt='%Y-%m-%d %H:%M:%S'
	)
	console_handler.setFormatter(console_formatter)

	logger.addHandler(file_handler)
	logger.addHandler(console_handler)
	return logger

# Load YAML configuration
def load_yaml_config():
	config_file = 'config.yaml'
	default_config = {
		'watch_dir': '/Users/Shared/AudiobookShare/incoming',
		'completed_dir': '/Users/Shared/AudiobookShare/ready_for_windows',
		'log_file': '~/Library/Logs/TelegramUploader.log'
	}
	
	if os.path.exists(config_file):
		with open(config_file, 'r') as f:
			config = yaml.safe_load(f)
			# Merge with defaults
			for key, value in default_config.items():
				if key not in config:
					config[key] = value
			return config
	else:
		return default_config

# Load configuration
app_config = load_yaml_config()
logger = configure_logging(app_config['log_file'])

# ======================
# CONFIGURATION
# ======================
CONFIG_FILE = 'config.ini'
SUPPORTED_EXTENSIONS = ('.mp3', '.m4a', '.m4b')
UPLOAD_OPTIONS = {
	'part_size_kb': 32768,
	'workers': 32,
	'supports_streaming': True,
	'connection_retries': 5
}

# ======================
# METADATA HANDLING
# ======================
class MetadataExtractor:
	@staticmethod
	def clean_text(text):
		if not text or text in ('Unknown', 'None'):
			return 'Unknown'
		if isinstance(text, list):
			text = text[0]
		# Allow hashtag '#' and brackets by adding them to allowed characters
		text = re.sub(r'[^\w\s\.,\-\'\&\#\[\]]', ' ', str(text).strip())
		text = re.sub(r'\s+', ' ', text)
		return text

	@staticmethod
	def get_audio_properties(file):
		props = {}
		try:
			if hasattr(file.info, 'bitrate'):
				props['bitrate'] = f"{int(file.info.bitrate/1000)} kbps"
			if hasattr(file.info, 'channels'):
				props['channels'] = "Stereo" if file.info.channels == 2 else "Mono"
			if hasattr(file.info, 'sample_rate'):
				sr = file.info.sample_rate
				props['sample_rate'] = f"{int(sr/1000)} kHz" if sr > 1000 else f"{sr} Hz"
			if hasattr(file.info, 'length'):
				props['duration'] = file.info.length
		except Exception as e:
			logger.warning(f"Metadata properties error: {str(e)}")
		return props

	@staticmethod
	def extract_metadata(file_path):
		metadata = {
			'title': Path(file_path).stem,
			'author': 'Unknown',
			'narrators': 'Unknown',
			'series': 'Unknown',
			'release_date': 'Unknown',
			'file_path': file_path,
			'channels': 'Unknown',
			'bitrate': 'Unknown',
			'sample_rate': 'Unknown',
			'duration': 'Unknown'
		}
		
		try:
			# Attempt to extract metadata, with added support for mutagen and tagging
			file = File(file_path)
			if not file:
				logger.warning(f"Could not identify file: {file_path}")
				return metadata

			# Extract audio properties
			metadata.update(MetadataExtractor.get_audio_properties(file))
			
			# Check if file has tags
			if hasattr(file, 'tags'):
				# Log all available tags for debugging
				logger.debug(f"Available tags for {file_path}: {list(file.tags.keys())}")

				# For MP3 files (ID3 tags)
				if file_path.lower().endswith('.mp3'):
					from mutagen.id3 import ID3
					try:
						id3 = ID3(file_path)
					except Exception:
						id3 = None

					if id3:
						# Extract series information
						if 'GRP1' in id3:
							metadata['series'] = id3['GRP1'].text[0]
							logger.debug(f"Found series in GRP1 frame: {metadata['series']}")
						elif 'TIT1' in id3:
							metadata['series'] = id3['TIT1'].text[0]
							logger.debug(f"Found series in TIT1 frame: {metadata['series']}")
						else:
							for frame in id3.getall('TXXX'):
								if frame.desc.lower() in ['grouping', 'series', 'set']:
									metadata['series'] = frame.text[0]
									logger.debug(f"Found series in TXXX frame ({frame.desc}): {metadata['series']}")
									break
						# Get title
						for tag in ['TIT2', 'TITLE', 'TT2']:
							if tag in file.tags:
								metadata['title'] = file.tags[tag][0]
								break
						# Get author
						for tag in ['TPE1', 'TPE2', 'ARTIST', 'TP1']:
							if tag in file.tags:
								metadata['author'] = file.tags[tag][0]
								break
						# Get narrators
						for tag in ['TCOM', 'COMPOSER', 'TP4']:
							if tag in file.tags:
								metadata['narrators'] = file.tags[tag][0]
								break

				# For M4A/M4B files (MP4 tags)
				else:
					tag_mappings = {
						'title': ['\xa9nam', '©nam'],
						'author': ['\xa9ART', '©ART', 'aART'],
						'narrators': ['©wrt', '\xa9wrt', 'TCOM', 'NARRATEDBY'],
						'series': ['©grp', '\xa9grp', 'TIT1', 'CONTENTGROUP']
					}
					for field, tags in tag_mappings.items():
						for tag in tags:
							if tag in file.tags:
								value = file.tags[tag]
								if isinstance(value, list):
									value = value[0]
								metadata[field] = str(value)
								break
					# Extract release date from RELEASETIME field
					release_time_tag = '----:com.apple.iTunes:RELEASETIME'
					if release_time_tag in file.tags:
						try:
							release_value = file.tags[release_time_tag]
							if isinstance(release_value, list):
								release_value = release_value[0]
							
							# Convert from bytes if needed and parse date
							if hasattr(release_value, 'datavalue'):
								# Handle bytes object properly
								if isinstance(release_value.datavalue, bytes):
									date_str = release_value.datavalue.decode('utf-8')
								else:
									date_str = str(release_value.datavalue)
							else:
								# Handle cases where it might be a bytes object directly
								if isinstance(release_value, bytes):
									date_str = release_value.decode('utf-8')
								else:
									date_str = str(release_value)
									# Remove any b'...' wrapper if present
									if date_str.startswith("b'") and date_str.endswith("'"):
										date_str = date_str[2:-1]

							# Parse YYYY-MM-DD format and convert to MM-DD-YY
							from datetime import datetime
							parsed_date = datetime.strptime(date_str.strip(), '%Y-%m-%d')
							metadata['release_date'] = parsed_date.strftime('%m-%d-%y')
							logger.debug(f"Extracted release date: {metadata['release_date']} from {date_str}")
						except Exception as e:
							logger.warning(f"Error parsing release date: {str(e)}")
					
					# Check for SOAL (Sort Album) which contains the full title with subtitle
					# Priority order: soal, albumsort, ALBUMSORT, TSOA
					for soal_tag in ['soal', 'albumsort', 'ALBUMSORT', 'TSOA']:
						if soal_tag in file.tags:
							soal_value = file.tags[soal_tag]
							if isinstance(soal_value, list):
								soal_value = soal_value[0]
							metadata['title'] = str(soal_value)
							logger.debug(f"Using SOAL for title: {metadata['title']}")
							break

			# If title is still filename, clean it up
			if metadata['title'] == Path(file_path).stem:
				clean_name = re.sub(r'[\-_\.]', ' ', metadata['title'])
				metadata['title'] = ' '.join(clean_name.split())

			# Clean all text fields
			for field in ['title', 'author', 'narrators', 'series']:
				if metadata[field] != 'Unknown':
					metadata[field] = MetadataExtractor.clean_text(metadata[field])

		except Exception as e:
			logger.warning(f"Metadata error for {file_path}: {str(e)}")
		
		# --- Added Support for Mutagen File Check ---
		try:
			# Attempt to re-open the file with mutagen to extract additional info if needed
			file = File(file_path)
			if file:
				# Update audio properties if available
				metadata.update(MetadataExtractor.get_audio_properties(file))
		except Exception:
			pass

		return metadata

# ======================
# UPLOAD MANAGER
# ======================
class UploadManager:
	def __init__(self, client, max_file_size):
		self.client = client
		self.max_file_size = max_file_size
		self.active_uploads = {}

	async def upload_file(self, file_path, caption, entity, target_name=""):
		retries = 3  # Define number of retries
		for attempt in range(retries):
			try:
				file_size = os.path.getsize(file_path)
				if file_size > self.max_file_size:
					raise ValueError(f"File exceeds {self.max_file_size/1024/1024}MB limit")

				attributes = await self.get_file_attributes(file_path)
				progress = self.create_progress_bar(file_path, target_name, file_size)

				try:
					message = await self.client.send_file(
						entity,
						file_path,
						caption=caption,
						attributes=attributes,
						progress_callback=lambda c,t: progress.update(c - progress.n),
						part_size_kb=UPLOAD_OPTIONS['part_size_kb'],
						workers=UPLOAD_OPTIONS['workers'],
						supports_streaming=True,
						connection_retries=UPLOAD_OPTIONS['connection_retries']
					)
					progress.close()
					return message
				except Exception as e:
					progress.close()
					raise

			except Exception as e:
				if "NoneType" in str(e) and attempt < retries - 1:
					logger.warning(f"Retrying upload (attempt {attempt+1}/{retries}): {file_path}")
					await asyncio.sleep(5)  # Wait before retrying
					continue
				logger.error(f"Upload failed: {str(e)}")
				return False

	def create_progress_bar(self, file_path, target_name, file_size):
		bar_format = "{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{rate_fmt}]"
		progress = tqdm_asyncio(
			total=file_size,
			unit='B',
			unit_scale=True,
			unit_divisor=1024,
		desc=f"{target_name} {os.path.basename(file_path)}",
			bar_format=bar_format,
			leave=False
		)
		self.active_uploads[file_path] = progress
		return progress

	async def get_file_attributes(self, file_path):
		ext = os.path.splitext(file_path)[1].lower()
		original_filename = os.path.basename(file_path)

		if ext in SUPPORTED_EXTENSIONS:
			file = File(file_path)
			duration = int(file.info.length) if hasattr(file.info, 'length') else 0
			metadata = MetadataExtractor.extract_metadata(file_path)
			return [
				DocumentAttributeAudio(
					duration=duration,
					title=metadata['title'],
					performer=metadata['author']
				),
				DocumentAttributeFilename(file_name=original_filename)
			]
		return [DocumentAttributeFilename(file_name=original_filename)]

# ======================
# CORE FUNCTIONALITY
# ======================
class ConfigManager:
	@staticmethod
	def load_config():
		config = configparser.ConfigParser()
		if os.path.exists(CONFIG_FILE):
			config.read(CONFIG_FILE, encoding='utf-8')
		return config

	@staticmethod
	def save_config(config):
		with open(CONFIG_FILE, 'w', encoding='utf-8') as configfile:
			config.write(configfile)

	@staticmethod
	def get_credentials():
		config = ConfigManager.load_config()
		if not config.has_section('Telegram'):
			config.add_section('Telegram')
		
		# Basic credentials
		required_fields = {
			'api_id': "Enter your Telegram API ID (from my.telegram.org): ",
			'api_hash': "Enter your Telegram API Hash: ",
			'phone': "Enter phone with country code (e.g., +1234567890): ",
		}
		
		for field, prompt in required_fields.items():
			if not config.has_option('Telegram', field):
				while True:
					value = input(prompt).strip()
					if value:
						config.set('Telegram', field, value)
						break
					print("Error: Field cannot be empty!")
		
		# Destination configuration
		if not config.has_section('Destinations'):
			config.add_section('Destinations')
			print("\n=== Destination Configuration ===")
			print("You can configure multiple destinations (groups/channels/saved messages)")
			print("Each destination requires an ID and type")
			
		# Create destinations section if it doesn't exist
		if not config.has_section('Destinations'):
			config.add_section('Destinations')
		
		# Get or set primary destination
		primary_set = False
		if config.has_option('Destinations', 'primary'):
			primary_set = True
			
		while True:
			print("\nCurrent destinations:")
			dest_list = []
			for name, value in config.items('Destinations'):
				if name == 'primary':
					continue
				try:
					dest_id, dest_type = value.split('|')
					dest_list.append((name, dest_id, dest_type))
					print(f"{len(dest_list)}. {name} (ID: {dest_id}, Type: {dest_type})")
				except ValueError:
					logger.warning(f"Skipping invalid destination: {name}={value}")
			
			# Add option to set primary destination
			print("\nOptions:")
			print("  [S]et primary destination")
			print("  [A]dd new destination")
			print("  [E]dit existing destination")
			print("  [D]elete destination")
			print("  [C]ontinue")
			
			action = input("\nChoose an action: ").strip().lower()
			
			if action == 's':
				if not dest_list:
					print("No destinations available to set as primary!")
					continue
					
				print("\nSelect primary destination:")
				for i, (name, dest_id, dest_type) in enumerate(dest_list):
					print(f"{i+1}. {name} (ID: {dest_id}, Type: {dest_type})")
				
				while True:
					choice = input("Enter number of primary destination: ").strip()
					if choice.isdigit():
						index = int(choice) - 1
						if 0 <= index < len(dest_list):
							primary_name = dest_list[index][0]
							config.set('Destinations', 'primary', primary_name)
							primary_set = True
							print(f"Set {primary_name} as primary destination")
							break
					print("Invalid selection. Please try again.")
					
			elif action == 'a':
				name = input("Enter destination name: ").strip()
				dest_id = input("Enter destination ID: ").strip()
				dest_type = input("Destination type [g]roup/[s]upergroup/[c]hannel/[p]ersonal: ").lower()
				config.set('Destinations', name, f"{dest_id}|{dest_type}")
				print(f"Added destination: {name}")
				
				# If no primary, set this as primary
				if not primary_set:
					config.set('Destinations', 'primary', name)
					primary_set = True
					print(f"Set {name} as primary destination")
					
			elif action == 'e':
				name = input("Enter destination name to edit: ").strip()
				if config.has_option('Destinations', name):
					new_id = input("New ID (press Enter to keep current): ").strip()
					new_type = input("New type [g/s/c/p] (press Enter to keep current): ").lower()
					current = config.get('Destinations', name)
					current_id, current_type = current.split('|')
					if new_id:
						current_id = new_id
					if new_type in ('g', 's', 'c', 'p'):
						current_type = new_type
					config.set('Destinations', name, f"{current_id}|{current_type}")
					print(f"Updated {name}")
					
					# If this was primary, update primary reference
					if config.get('Destinations', 'primary') == name:
						print(f"Updated primary destination: {name}")
				else:
					print("Destination not found!")
					
			elif action == 'd':
				name = input("Enter destination name to delete: ").strip()
				if name == config.get('Destinations', 'primary', fallback=None):
					print("Cannot delete primary destination! Set a new primary first.")
				elif config.has_option('Destinations', name):
					config.remove_option('Destinations', name)
					print(f"Deleted {name}")
				else:
					print("Destination not found!")
					
			elif action == 'c':
				if not any(name != 'primary' for name in config.options('Destinations')):
					print("Error: You must configure at least one destination!")
					continue
				break
			else:
				print("Invalid choice. Please enter S, A, E, D, or C.")
		
		ConfigManager.save_config(config)
		return config

class UploadLogger:
	def __init__(self, session_id=None):
		self.session_id = session_id or datetime.now().strftime("%Y%m%d_%H%M%S")
		self.log_dir = "upload_logs"
		os.makedirs(self.log_dir, exist_ok=True)
		self.log_file = os.path.join(self.log_dir, f"session_{self.session_id}.json")
		self.skip_file = "uploaded_files.txt"
		self.log_data = {
			'session_start': datetime.now().isoformat(),
			'telegram_premium': None,
			'max_file_size': None,
			'upload_mode': None,
			'use_completed_folder': None,
			'successful': [],
			'failed': []
		}
		self.load_skip_list()
		
	def set_premium_status(self, has_premium, max_file_size):
		self.log_data['telegram_premium'] = has_premium
		self.log_data['max_file_size'] = max_file_size
		self._save_log()
		
	def set_upload_mode(self, mode):
		self.log_data['upload_mode'] = mode
		self._save_log()
		
	def set_completed_folder_pref(self, use_completed):
		self.log_data['use_completed_folder'] = use_completed
		self._save_log()
		
	def load_skip_list(self):
		self.skip_list = set()
		if os.path.exists(self.skip_file):
			with open(self.skip_file, 'r', encoding='utf-8') as f:
				self.skip_list = set(line.strip() for line in f if line.strip())
	
	def add_to_skip_list(self, file_path):
		filename = os.path.basename(file_path)
		stem = Path(filename).stem
		entries_to_add = {file_path, filename, stem}
		new_entries = entries_to_add - self.skip_list
		if new_entries:
			self.skip_list.update(new_entries)
			with open(self.skip_file, 'a', encoding='utf-8') as f:
				for entry in new_entries:
					f.write(f"{entry}\n")
			
	def is_uploaded(self, file_path):
		filename = os.path.basename(file_path)
		stem = Path(filename).stem
		if file_path in self.skip_list:
			return True
		if filename in self.skip_list:
			return True
		for skipped_file in self.skip_list:
			if stem == Path(skipped_file).stem:
				return True
		return False

	def log_success(self, file_path, metadata, destinations):
		entry = {
			'file_path': file_path,
			'metadata': metadata,
			'destinations': destinations,
			'timestamp': datetime.now().isoformat()
		}
		self.log_data['successful'].append(entry)
		self._save_log()
		
	def log_failure(self, file_path, destination, error):
		entry = {
			'file_path': file_path,
			'destination': destination,
			'error': str(error),
			'timestamp': datetime.now().isoformat()
		}
		self.log_data['failed'].append(entry)
		self._save_log()
		
	def _save_log(self):
		try:
			with open(self.log_file, 'w', encoding='utf-8') as f:
				json.dump(self.log_data, f, indent=2, ensure_ascii=False)
		except Exception as e:
			logger.error(f"Couldn't save log file: {str(e)}")

	def cleanup_old_logs(self, max_days=30):
		now = datetime.now()
		for filename in os.listdir(self.log_dir):
			if filename.startswith('session_') and filename.endswith('.json'):
				filepath = os.path.join(self.log_dir, filename)
				file_time = datetime.fromtimestamp(os.path.getmtime(filepath))
				if (now - file_time).days > max_days:
					os.remove(filepath)
					logger.info(f"Removed old log: {filename}")

# ======================
# SequentialUpload
# ======================
class SequentialUploadQueue:
	def __init__(self, uploader):
		self.uploader = uploader
		self.queue = asyncio.Queue()
		self.processing_task = None
		self.active = False
		self.stopping = False  # Add stopping flag
		self.pbar = None
		self.total_files = 0
		self.processed_files = 0

	async def start(self):
		"""Start the queue processing - but don't create progress bar yet"""
		self.active = True
		self.processing_task = asyncio.create_task(self.process_queue())
		# Don't create progress bar here - wait until we have files

	def create_progress_bar(self):
		"""Create progress bar with current totals"""
		if not self.pbar:
			self.pbar = tqdm_asyncio(
				total=self.total_files,
				desc=f"📤 Queue: {self.queue.qsize()} waiting | Processed: {self.processed_files}/{self.total_files}",
				unit="file",
				bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} files",
				dynamic_ncols=True,
				position=0
			)

	async def add_file(self, file_path):
		"""Add file to queue and update progress bar"""
		if self.stopping:
			logger.warning(f"Ignoring file during shutdown: {file_path}")
			return
			
		self.total_files += 1
		await self.queue.put(file_path)
		
		# Create progress bar if it doesn't exist and we have files
		if not self.pbar and self.total_files > 0:
			self.create_progress_bar()
		
		# Update existing progress bar
		if self.pbar:
			self.pbar.total = self.total_files
			self.update_status()

	def update_status(self):
		"""Update progress bar status and force refresh"""
		if not self.pbar:
			return
			
		waiting = self.queue.qsize()
		
		# Create status message
		if waiting > 0:
			status = f"📤 Queue: {waiting} waiting | Processed: {self.processed_files}/{self.total_files}"
		else:
			status = f"📤 Queue: Waiting for files | Processed: {self.processed_files}/{self.total_files}"
		
		# Update progress bar properties
		self.pbar.set_description(status)
		self.pbar.n = self.processed_files
		self.pbar.total = self.total_files
		
		# Force display update
		self.pbar.refresh()
		self.pbar.display()

	async def process_queue(self):
		"""Process files from the queue"""
		while self.active and not self.stopping:
			try:
				file_path = await self.queue.get()
				
				# Check if we're shutting down
				if self.stopping:
					self.queue.task_done()
					break
					
				# Update progress bar to show current processing
				if self.pbar:
					filename = os.path.basename(file_path)
					self.pbar.set_description(f"📤 Processing: {filename}...")
					self.pbar.refresh()
					self.pbar.display()

				# Process the file
				metadata = MetadataExtractor.extract_metadata(file_path)
				caption = self.uploader.format_caption(metadata)
				await self.uploader.upload_file(file_path, caption)

				# Update processed count and refresh status
				self.processed_files += 1
				if self.pbar:
					self.pbar.update(1)  # Increment the progress bar
					self.update_status()

			except asyncio.CancelledError:
				break  # Gracefully exit on cancellation
			except Exception as e:
				logger.error(f"Error processing {file_path}: {str(e)}")
			finally:
				if not self.stopping:
					self.queue.task_done()

		logger.info("Queue processing stopped")

	async def stop(self):
		"""Stop the queue processing"""
		self.stopping = True  # Set stopping flag first
		self.active = False
		
		# Cancel any ongoing processing
		if self.processing_task:
			self.processing_task.cancel()
			try:
				await self.processing_task
			except asyncio.CancelledError:
				pass
		
		# Close progress bar if exists
		if self.pbar:
			self.pbar.close()
			self.pbar = None
			
		# Clear the queue to prevent further processing
		while not self.queue.empty():
			try:
				self.queue.get_nowait()
				self.queue.task_done()
			except asyncio.QueueEmpty:
				break
				
		return self.processed_files

class DirectoryWatcher:
	def __init__(self, uploader, directory, sequential_queue=None):
		self.uploader = uploader
		self.directory = directory
		self.sequential_queue = sequential_queue
		self.observer = Observer()
		self.event_handler = FileHandler(uploader, directory, sequential_queue)

	def start(self):
		self.observer.schedule(self.event_handler, self.directory, recursive=True)
		self.observer.start()
		logger.info(f"Started watching directory: {self.directory}")

	def stop(self):
		self.observer.stop()
		self.observer.join()

class FileHandler(FileSystemEventHandler):
	def __init__(self, uploader, root_dir, sequential_queue):
		self.uploader = uploader
		self.root_dir = root_dir
		self.sequential_queue = sequential_queue
		self.completed_dir = os.path.join(root_dir, "completed")
		self.processed_files = set()
		self.main_loop = asyncio.get_event_loop()

	def on_created(self, event):
		if not event.is_directory:
			file_path = os.path.abspath(event.src_path)
			if not file_path.startswith(str(PurePath(self.completed_dir))) and \
			   file_path.lower().endswith(SUPPORTED_EXTENSIONS) and \
			   file_path not in self.processed_files:
				
				# Add to processed files immediately
				self.processed_files.add(file_path)
				
				# Schedule stability check
				self.main_loop.call_soon_threadsafe(
					lambda: asyncio.create_task(
						self.check_file_stability(file_path)
					)
				)

	async def check_file_stability(self, file_path, check_interval=2, stable_period=5):
		"""
		Wait until the file size remains constant for stable_period seconds
		before processing it
		"""
		last_size = -1
		stable_time = 0
		start_time = time.time()
		
		while stable_time < stable_period:
			try:
				current_size = os.path.getsize(file_path)
			except OSError:
				# File might have been moved or deleted
				self.processed_files.discard(file_path)
				return
	
			if current_size == last_size:
				stable_time += check_interval
			else:
				stable_time = 0
				last_size = current_size
	
			await asyncio.sleep(check_interval)
			
			# Timeout after 5 minutes to avoid infinite loop
			if time.time() - start_time > 300:
				logger.warning(f"Timeout waiting for file to stabilize: {file_path}")
				self.processed_files.discard(file_path)
				return
	
		# File is stable, process it
		logger.info(f"File is stable, processing: {file_path}")
		
		# Ensure sequential queue is active if it exists
		if self.sequential_queue and not self.sequential_queue.active:
			await self.sequential_queue.start()
			
		if self.sequential_queue:
			# Add to sequential queue for modes 2/3
			await self.sequential_queue.add_file(file_path)
		else:
			# Process immediately for mode 1
			await self.process_file(file_path)
		
		self.processed_files.discard(file_path)

	async def process_file(self, file_path):
		try:
			if self.uploader.upload_logger.is_uploaded(file_path):
				logger.info(f"Skipping already uploaded file: {file_path}")
				return

			# Fix permissions in case file arrived via network share with wrong perms
			try:
				os.chmod(file_path, 0o644)
			except Exception as perm_err:
				logger.warning(f"Could not fix permissions for {file_path}: {perm_err}")

			metadata = MetadataExtractor.extract_metadata(file_path)
			caption = self.uploader.format_caption(metadata)
			
			logger.info(f"Processing: {metadata['title']}")
			if await self.uploader.upload_file(file_path, caption):
				if self.uploader.use_completed_folder:
					self.uploader.move_to_completed(file_path)
		except Exception as e:
			logger.error(f"Error processing new file {file_path}: {str(e)}")

class AudiobookUploader:
	def __init__(self):
		self.config = ConfigManager.get_credentials()
		self.api_id = int(self.config.get('Telegram', 'api_id'))
		self.api_hash = self.config.get('Telegram', 'api_hash')
		self.phone = self.config.get('Telegram', 'phone')
		self.client = None
		self.upload_manager = None
		self.max_file_size = 2000 * 1024 * 1024  # 2GB
		self.concurrent_uploads = 1
		self.upload_mode = None
		self.use_completed_folder = True
		self.root_dir = None
		self.upload_logger = UploadLogger()
		self.watcher = None
		self.sequential_queue = None
		self.initial_files = []
		
		# Load destinations
		self.destinations = {}
		self.primary_destination = None
		
		# Load destinations from config
		for name, value in self.config.items('Destinations'):
			if name == 'primary':
				self.primary_destination = value
			else:
				try:
					dest_id, dest_type = value.split('|')
					self.destinations[name] = {
						'id': int(dest_id),
						'type': dest_type
					}
				except ValueError:
					logger.warning(f"Invalid destination format for {name}: {value}")
		
		# Verify primary destination exists
		if not self.primary_destination or self.primary_destination not in self.destinations:
			logger.error("Primary destination not configured or invalid!")
			# Print available destinations for debugging
			if self.destinations:
				logger.error(f"Available destinations: {', '.join(self.destinations.keys())}")
				# Instead of exiting, use the first destination as primary
				first_dest = next(iter(self.destinations.keys()))
				logger.warning(f"Using first destination as primary: {first_dest}")
				self.primary_destination = first_dest
			else:
				logger.critical("No valid destinations configured!")
				sys.exit(1)
		
		logger.info(f"Primary destination: {self.primary_destination}")
		logger.info(f"Configured {len(self.destinations)} destinations")
		
		# Load cover destination IDs from UploadOptions
		self.cover_destination_ids = []
		if self.config.has_section('UploadOptions'):
			if self.config.has_option('UploadOptions', 'cover_destination_ids'):
				cover_ids_str = self.config.get('UploadOptions', 'cover_destination_ids')
				self.cover_destination_ids = [int(id.strip()) for id in cover_ids_str.split(',')]
				logger.info(f"Covers will be sent to {len(self.cover_destination_ids)} specific destination(s)")

	async def initialize_client(self):
		max_retries = 3
		retry_delay = 5
		
		for attempt in range(max_retries):
			try:
				self.client = TelegramClient(
					'audiobook_uploader', 
					self.api_id, 
					self.api_hash,
					system_version="4.16.30-vxTelegramUploader",
					device_model="TelegramUploader",
					app_version="7.0",
					connection_retries=5,
					auto_reconnect=True
				)
				await self.client.start(self.phone)
				await self.check_premium_status()
				self.upload_manager = UploadManager(self.client, self.max_file_size)
				logger.info("Telegram connection established")
				return
			except (RPCError, ConnectionError) as e:
				if attempt < max_retries - 1:
					logger.warning(f"Connection failed (attempt {attempt + 1}/{max_retries}): {str(e)}")
					await asyncio.sleep(retry_delay)
					continue
				raise
			except Exception as e:
				logger.error(f"Failed to initialize client: {str(e)}")
				raise

	async def check_premium_status(self):
		try:
			me = await self.client.get_me()
			has_premium = getattr(me, 'premium', False)
			
			if not has_premium and hasattr(me, 'emoji_status'):
				has_premium = me.emoji_status is not None
			if not has_premium:
				# Check via account features
				account = await self.client.get_me()
				if hasattr(account, 'premium') and account.premium:
					has_premium = True
			
			self.max_file_size = 4000 * 1024 * 1024 if has_premium else 2000 * 1024 * 1024
			self.upload_logger.set_premium_status(has_premium, self.max_file_size)
			logger.info(f"Using {'Premium' if has_premium else 'Standard'} account limits")
			
		except Exception as e:
			logger.warning(f"Premium check failed: {str(e)}")
			self.max_file_size = 2000 * 1024 * 1024

	async def prompt_upload_options(self):
		print("\nUpload mode options:")
		print("1. Upload to primary destination only")
		print("2. Upload to primary + forward to other destinations")
		print("3. Upload to primary + forward to other destinations + saved messages")
		
		while True:
			choice = input("Select upload mode (1/2/3): ").strip()
			if choice in ('1', '2', '3'):
				self.upload_mode = choice
				mode_map = {
					'1': 'primary_only',
					'2': 'primary_and_forward',
					'3': 'primary_forward_and_saved'
				}
				self.upload_logger.set_upload_mode(mode_map[choice])
				
				# For modes 2 and 3, force single concurrent upload
				if choice in ('2', '3'):
					if self.concurrent_uploads != 1:
						print("Note: Modes 2 and 3 require sequential uploads (auto-set to 1)")
						self.concurrent_uploads = 1
				break
			print("Invalid choice. Please enter 1, 2, or 3.")
		
		while True:
			move_option = input("Move completed files to 'completed' folder? (y/n): ").strip().lower()
			if move_option in ('y', 'n'):
				self.use_completed_folder = (move_option == 'y')
				self.upload_logger.set_completed_folder_pref(self.use_completed_folder)
				break
			print("Please enter 'y' or 'n'")

	def move_to_completed(self, file_path):
		try:
			# Use configured completed_dir from YAML config
			completed_dir = os.path.expanduser(app_config['completed_dir'])
			
			os.makedirs(completed_dir, exist_ok=True)
			dest_path = str(PurePath(completed_dir) / os.path.basename(file_path))
			
			if not os.path.exists(file_path):
				logger.error(f"Original file missing: {file_path}")
				return
				
			shutil.move(file_path, dest_path)
			logger.info(f"Moved to completed: {dest_path}")
			
			if not os.path.exists(dest_path):
				logger.error(f"Move verification failed: {dest_path}")

		except FileExistsError:
			logger.warning(f"Already exists in completed: {os.path.basename(file_path)}")
		except Exception as e:
			logger.error(f"Move error: {str(e)}")

	def format_caption(self, metadata):
		duration_str = "Unknown"
		if metadata['duration'] != 'Unknown':
			try:
				total_seconds = int(metadata['duration'])
				hours = total_seconds // 3600
				minutes = (total_seconds % 3600) // 60
				seconds = total_seconds % 60
				duration_str = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
			except:
				pass
		
		lines = [
			metadata['title'],
			f"by {metadata['author']}" if metadata['author'] != 'Unknown' else None,
			f"Narrated by {metadata['narrators']}" if metadata['narrators'] != 'Unknown' else None,
			f"Length: {duration_str}" if duration_str != 'Unknown' else None,
			f"Release date: {metadata['release_date']}" if metadata['release_date'] != 'Unknown' else None
		]
	
		tech_details = []
		if metadata['bitrate'] != 'Unknown':
			tech_details.append(metadata['bitrate'])
		if metadata['channels'] != 'Unknown':
			tech_details.append(metadata['channels'])
		if metadata['sample_rate'] != 'Unknown':
			tech_details.append(metadata['sample_rate'])
		tech_details.append(os.path.splitext(metadata['file_path'])[1][1:].upper())
		
		if tech_details:
			lines.append("\n" + " | ".join(tech_details))
		lines.append("#Audiobook")
	
		return "\n".join(filter(None, lines))

	async def upload_file(self, file_path, caption):
		try:
			if self.upload_logger.is_uploaded(file_path):
				logger.info(f"Skipping: {os.path.basename(file_path)}")
				return True
				
			uploaded_destinations = []
			errors = []
			
			# Step 1: Upload to primary destination
			primary_name = self.primary_destination
			primary_dest = self.destinations[primary_name]
			primary_entity = await self.client.get_input_entity(primary_dest['id'])
			
			logger.info(f"📤 Uploading to primary destination: {primary_name}")
			message = await self.upload_manager.upload_file(
				file_path, caption, primary_entity, primary_name
			)
			
			if not message:
				logger.error(f"Primary upload to {primary_name} failed")
				return False
				
			uploaded_destinations.append(primary_name)
			logger.info(f"✅ Uploaded to {primary_name}")
			
			# Send cover to primary if configured
			if primary_dest['id'] in self.cover_destination_ids:
				try:
					# Extract cover from m4b file
					from mutagen.mp4 import MP4
					audio = MP4(file_path)
					if 'covr' in audio.tags:
						cover_data = audio.tags['covr'][0]
						# Save cover as temp file
						cover_path = f"{file_path}.cover.jpg"
						with open(cover_path, 'wb') as f:
							f.write(cover_data)
						# Upload cover
						await self.client.send_file(
							primary_entity,
							cover_path,
							caption="📕 Cover"
						)
						logger.info(f"Sent cover for {os.path.basename(file_path)}")
						# Delete temp cover file
						try:
							os.remove(cover_path)
						except:
							pass
				except Exception as e:
					logger.warning(f"Cover upload failed: {e}")
			
			# Step 2: Forward to other destinations if requested
			if self.upload_mode in ('2', '3'):
				# FIX: Remove type filter to include all destinations
				other_destinations = [
					name for name in self.destinations 
					if name != primary_name  # Only exclude primary
				]
				
				if other_destinations:
					logger.info(f"⏩ Forwarding to {len(other_destinations)} other destinations")
					
					for dest_name in other_destinations:
						try:
							dest = self.destinations[dest_name]
							entity = await self.client.get_input_entity(dest['id'])
							
							# COPY FILE (no forward attribution)
							await self.client.send_file(
								entity,
								message.media,
								caption=caption
							)
							uploaded_destinations.append(dest_name)
							logger.info(f"✅ Forwarded to {dest_name}")
						except Exception as e:
							logger.error(f"🚫 Forward to {dest_name} failed: {str(e)}")
							self.upload_logger.log_failure(file_path, dest_name, e)
							errors.append(f"{dest_name}: {str(e)}")
			
			# Step 3: Copy to saved messages if requested
			if self.upload_mode == '3':
				try:
					saved_entity = await self.client.get_me()
					# COPY FILE (no forward attribution)
					await self.client.send_file(
						saved_entity,
						message.media,
						caption=caption
					)
					uploaded_destinations.append("Saved Messages")
					logger.info("✅ Copied to Saved Messages")
				except Exception as e:
					logger.error(f"🚫 Copy to Saved Messages failed: {str(e)}")
					self.upload_logger.log_failure(file_path, "Saved Messages", e)
					errors.append(f"Saved Messages: {str(e)}")
			
			# Final handling
			if uploaded_destinations:
				metadata = MetadataExtractor.extract_metadata(file_path)
				self.upload_logger.log_success(file_path, metadata, uploaded_destinations)
				self.upload_logger.add_to_skip_list(file_path)
				if self.use_completed_folder:
					self.move_to_completed(file_path)
				return True
			else:
				logger.error(f"All operations failed for {os.path.basename(file_path)}")
				return False
				
		except Exception as e:
			logger.error(f"Upload process failed: {str(e)}")
			return False

	async def process_directory(self, root_dir, watch=False):
		self.upload_logger.cleanup_old_logs()
		self.root_dir = root_dir
		
		if not os.path.isdir(root_dir):
			logger.error(f"Invalid directory: {root_dir}")
			return
	
		if not self.client.is_connected():
			try:
				await self.client.connect()
				logger.info("Reconnected to Telegram")
			except Exception as e:
				logger.error(f"Reconnection failed: {str(e)}")
				return
				
		# Print directory header
		print(f"\n{'='*50}")
		print(f"Processing directory: {root_dir}")
		print(f"{'*' * 50}")
		
		# Initialize sequential queue for watch mode and modes 2/3
		# Watch mode ALWAYS uses sequential queue so periodic tasks can run
		if watch or self.upload_mode in ('2', '3'):
			self.sequential_queue = SequentialUploadQueue(self)
			await self.sequential_queue.start()  # Start queue processing immediately
		
		# Collect files to process
		files = []
		skipped_count = 0
		for ext in SUPPORTED_EXTENSIONS:
			for f in Path(root_dir).rglob(f'*{ext}'):
				file_path = str(f)
				if not file_path.startswith(os.path.join(root_dir, "completed")):
					if self.upload_logger.is_uploaded(file_path):
						skipped_count += 1
					else:
						files.append(file_path)
		
		# Store initial file count
		self.initial_files = files.copy()
		initial_file_count = len(files)  # Total files found
		print_file_count = len(files)     # For display purposes
		
		if not files and skipped_count == 0:
			logger.warning(f"No audiobooks found in {root_dir}")
		else:
			# Use print_file_count here instead of initial_file_count
			logger.info(f"Found {print_file_count} new audiobook(s) and {skipped_count} skipped (already uploaded)")
			logger.info(f"Max file size: {self.max_file_size/1024/1024}MB")
			
			if files:
				# In watch mode, always use sequential queue; otherwise check mode
				if watch or self.upload_mode in ('2', '3'):
					# Add files to sequential queue
					for file_path in files:
						await self.sequential_queue.add_file(file_path)
						self.sequential_queue.update_status()
				else:
					# Process files concurrently for mode 1 (non-watch)
					semaphore = asyncio.Semaphore(self.concurrent_uploads)
					
					# Create progress bar for batch processing
					with tqdm_asyncio(
						total=len(files),
						desc="📊 Processing existing files",
						unit="file",
						bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}]",
						dynamic_ncols=True
					) as batch_pbar:
						
						async def process_file(file_path):
							async with semaphore:
								try:
									metadata = MetadataExtractor.extract_metadata(file_path)
									caption = self.format_caption(metadata)
									
									# Update progress bar description
									batch_pbar.set_description(f"📊 Processing: {metadata['title']}...")
									
									result = await self.upload_file(file_path, caption)
									batch_pbar.update(1)
									return result
								except Exception as e:
									logger.error(f"Error processing {file_path}: {str(e)}")
									batch_pbar.update(1)
									return False
						
						tasks = [asyncio.create_task(process_file(f)) for f in files]
						results = await asyncio.gather(*tasks)
						
						success = sum(results)
						failed = len(results) - success
						
						# Print per-directory summary
						print(f"\n{'='*50}")
						print(f"Directory Summary: {root_dir}")
						print(f"{'='*50}")
						print(f"Skipped files:  {skipped_count}")
						print(f"Uploaded files: {success}")
						print(f"Failed files:   {failed}")
						print(f"{'='*50}")
	
		# Start watcher if requested
		if watch:
			logger.info("👀 Starting watch mode...")
			self.watcher = DirectoryWatcher(self, root_dir, self.sequential_queue)
			self.watcher.start()
			
			try:
				while True:
					# Update queue status every 10 seconds
					await asyncio.sleep(10)
					if self.sequential_queue:
						self.sequential_queue.update_status()
			except KeyboardInterrupt:
				self.watcher.stop()
				logger.info("🛑 Stopped watching directory")
			finally:
				# Print final summary when watch mode ends
				if self.sequential_queue:
					processed_count = await self.sequential_queue.stop()
					total_files_queued = self.sequential_queue.total_files  # Use total queued files
					files_added_during_watch = total_files_queued - initial_file_count
				else:
					processed_count = initial_file_count
					total_files_queued = initial_file_count
					files_added_during_watch = 0
				
				print(f"\n{'='*50}")
				print(f"Final Summary: {root_dir}")
				print(f"{'='*50}")
				print(f"Initial files: {initial_file_count}")
				print(f"Files added during watch: {files_added_during_watch}")
				print(f"Total files queued: {total_files_queued}")
				print(f"Successfully uploaded: {processed_count}")
				print(f"Skipped files: {skipped_count}")
				print(f"{'='*50}")
		else:
			# If not in watch mode, wait for sequential queue to finish
			if self.sequential_queue:
				# Wait for queue to empty
				await self.sequential_queue.queue.join()
				processed_count = await self.sequential_queue.stop()
				total_files_queued = self.sequential_queue.total_files
			
				# Print summary for sequential processing
				print(f"\n{'='*50}")
				print(f"Directory Summary: {root_dir}")
				print(f"{'='*50}")
				print(f"Total files queued: {total_files_queued}")
				print(f"Successfully uploaded: {processed_count}")
				print(f"Skipped files: {skipped_count}")
				print(f"{'='*50}")

async def shutdown(loop, uploader=None):
	"""Clean shutdown procedure"""
	logger.info("Shutting down...")
	
	# Cancel all running tasks
	tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
	for task in tasks:
		task.cancel()
	
	# Stop components in order
	if uploader:
		# Stop directory watcher first
		if uploader.watcher:
			uploader.watcher.stop()
			
		# Stop sequential queue
		if uploader.sequential_queue:
			await uploader.sequential_queue.stop()
			
		# Disconnect Telegram client
		if uploader.client and uploader.client.is_connected():
			await uploader.client.disconnect()
	
	# Wait for all tasks to finish cancellation
	await asyncio.gather(*tasks, return_exceptions=True)
	
	# Stop event loop
	loop.stop()
	logger.info("Shutdown complete")

async def main():
	loop = asyncio.get_running_loop()
	uploader = None

	# Only add signal handler for non-Windows platforms
	if sys.platform != 'win32':
		loop.add_signal_handler(
			signal.SIGINT, 
			lambda: asyncio.create_task(shutdown(loop, uploader))
		)

	# Check for command-line arguments
	watch_mode = False
	watch_directory = None
	
	if len(sys.argv) > 1:
		if '--watch' in sys.argv:
			watch_mode = True
			watch_index = sys.argv.index('--watch')
			if watch_index + 1 < len(sys.argv):
				watch_directory = sys.argv[watch_index + 1]
			else:
				watch_directory = app_config['watch_dir']
				
	if not watch_mode:
		print("Telegram Audiobook Uploader v7.0")
		print("--------------------------------")
		print("Features:")
		print("- Single upload + multiple forwarding")
		print("- Multiple destination support")
		print("- Premium account detection")
		print("- Automatic file organization")
		print("- Real-time directory watching")
	
	try:
		uploader = AudiobookUploader()
		await uploader.initialize_client()
		
		if watch_mode:
			# Auto-configure for watch mode
			uploader.concurrent_uploads = 1
			uploader.upload_mode = '1'  # Primary only for automated mode
			uploader.use_completed_folder = True
			uploader.upload_logger.set_upload_mode('primary_only')
			uploader.upload_logger.set_completed_folder_pref(True)
			
			logger.info(f"Starting watch mode for: {watch_directory}")
			await uploader.process_directory(watch_directory, watch=True)
		else:
			# Interactive mode
			while True:
				try:
					concurrent = input("How many concurrent uploads? (1-4): ").strip()
					concurrent = int(concurrent)
					if 1 <= concurrent <= 4:
						uploader.concurrent_uploads = concurrent
						break
					print("Please enter between 1-4")
				except ValueError:
					print("Invalid number")
			
			await uploader.prompt_upload_options()
			
			while True:
				path = input("\nEnter audiobook directory (or 'quit' to exit): ").strip()
				if path.lower() in ('quit', 'exit'):
					break
					
				if os.path.isdir(path):
					watch = input("Watch for new files? (y/n): ").strip().lower() == 'y'
					await uploader.process_directory(path, watch=watch)
				else:
					print("Error: Invalid directory path!")
					
	except KeyboardInterrupt:
		if not watch_mode:
			print("\nOperation cancelled by user.")
		else:
			logger.info("Watch mode stopped by user.")
	except asyncio.CancelledError:
		logger.info("Shutdown complete")
	except Exception as e:
		logger.critical(f"Fatal error: {str(e)}")
	finally:
		# Final cleanup if shutdown wasn't triggered by signal
		if uploader is not None:
			if hasattr(uploader, 'watcher') and uploader.watcher:
				uploader.watcher.stop()
			if hasattr(uploader, 'sequential_queue') and uploader.sequential_queue:
				await uploader.sequential_queue.stop()
			if uploader.client and uploader.client.is_connected():
				await uploader.client.disconnect()
		if not watch_mode:
			print("\nSession log saved to: upload_logs/")
			print("Uploaded files recorded in: uploaded_files.txt")

if __name__ == "__main__":
	asyncio.run(main())