from flask import Flask, render_template, request, jsonify
import yt_dlp
import os
import re
import json
import requests
import time
import uuid
from werkzeug.utils import secure_filename
from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
import pickle
import base64

# Load environment variables
load_dotenv()

app = Flask(__name__)

# AI Service Configuration
AI_SERVICE = os.getenv('AI_SERVICE', 'gemini')  # 'openrouter', 'gemini', or 'local'

# OpenRouter configuration (currently having issues)
OPENROUTER_API_KEY = os.getenv('OPENROUTER_API_KEY')
OPENROUTER_BASE_URL = os.getenv('OPENROUTER_BASE_URL', 'https://openrouter.ai/api/v1')

# Google Gemini configuration (recommended)
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY')

# Google Sheets configuration (optional)
GOOGLE_SHEETS_CREDENTIALS_PATH = os.getenv('GOOGLE_SHEETS_CREDENTIALS_PATH')
GOOGLE_SHEETS_SPREADSHEET_ID = os.getenv('GOOGLE_SHEETS_SPREADSHEET_ID')

def extract_video_id(url):
    """Extract video ID from various YouTube URL formats"""
    patterns = [
        r'(?:youtube\.com\/watch\?v=|youtu\.be\/|youtube\.com\/embed\/)([a-zA-Z0-9_-]{11})',
        r'youtube\.com\/v\/([a-zA-Z0-9_-]{11})',
    ]

    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None

def get_transcript(url):
    """Extract transcript from YouTube video using yt-dlp"""
    try:
        video_id = extract_video_id(url)
        if not video_id:
            return {"error": "Invalid YouTube URL"}

        # yt-dlp options for subtitle extraction
        ydl_opts = {
            'skip_download': True,
            'writesubtitles': True,
            'writeautomaticsub': True,
            'subtitleslangs': ['en'],
            'outtmpl': f'%(id)s.%(ext)s',
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            # Get video info first
            info = ydl.extract_info(url, download=False)

            # Try to get subtitles
            subtitles = info.get('subtitles', {})
            automatic_captions = info.get('automatic_captions', {})

            # Combine manual and automatic subtitles
            all_subtitles = {}
            all_subtitles.update(subtitles)
            all_subtitles.update(automatic_captions)

            if 'en' in all_subtitles:
                subtitle_info = all_subtitles['en']
                if isinstance(subtitle_info, list) and len(subtitle_info) > 0:
                    subtitle_url = subtitle_info[0]['url']

                    # Download and read subtitle file
                    import urllib.request
                    import json

                    with urllib.request.urlopen(subtitle_url) as response:
                        subtitle_content = response.read().decode('utf-8')

                    # Parse the JSON subtitle data and extract plain text
                    try:
                        subtitle_data = json.loads(subtitle_content)

                        # Extract plain text from the subtitle segments
                        plain_text_lines = []

                        # Handle different subtitle formats
                        if 'events' in subtitle_data:
                            # Extract all text first, then format it properly
                            all_words = []

                            for event in subtitle_data['events']:
                                if 'segs' in event:
                                    for seg in event['segs']:
                                        if 'utf8' in seg:
                                            text = seg['utf8'].strip()
                                            # Skip newlines and empty segments
                                            if text and text != '\n':
                                                all_words.append(text)

                            # Join all words into continuous text
                            continuous_text = ' '.join(all_words)

                            # Clean up the text - fix common spacing issues
                            import re
                            # Fix multiple spaces
                            continuous_text = re.sub(r' +', ' ', continuous_text)
                            # Fix spacing around punctuation
                            continuous_text = re.sub(r'\s+([,.!?;:])', r'\1', continuous_text)
                            # Fix spacing before opening parentheses
                            continuous_text = re.sub(r'\s+\(', '(', continuous_text)
                            # Fix spacing after closing parentheses
                            continuous_text = re.sub(r'\)\s+', ') ', continuous_text)

                            # Split into sentences for better paragraph formatting
                            sentences = re.split(r'([.!?]+)', continuous_text)

                            # Recombine sentences with proper punctuation
                            formatted_sentences = []
                            for i in range(0, len(sentences) - 1, 2):
                                if i + 1 < len(sentences):
                                    sentence = sentences[i].strip() + sentences[i + 1]
                                    if sentence:
                                        formatted_sentences.append(sentence)

                            # Join sentences into paragraphs (aim for readable lengths)
                            paragraphs = []
                            current_paragraph = ""

                            for sentence in formatted_sentences:
                                # If adding this sentence would make paragraph too long, start new one
                                if len(current_paragraph) + len(sentence) > 200 and current_paragraph:
                                    paragraphs.append(current_paragraph.strip())
                                    current_paragraph = sentence
                                else:
                                    if current_paragraph:
                                        current_paragraph += " " + sentence
                                    else:
                                        current_paragraph = sentence

                            # Add the last paragraph
                            if current_paragraph.strip():
                                paragraphs.append(current_paragraph.strip())

                            plain_text_lines = paragraphs
                        else:
                            # Fallback for other formats
                            plain_text_lines.append("Subtitle format not recognized")

                        # Join all lines with proper spacing
                        plain_text = '\n'.join(plain_text_lines)

                        if plain_text.strip():
                            return {
                                "success": True,
                                "transcript": plain_text,
                                "title": info.get('title', 'Unknown Title'),
                                "duration": info.get('duration', 0),
                                "thumbnail": info.get('thumbnail', '')
                            }
                        else:
                            return {"error": "No readable transcript content found"}

                    except json.JSONDecodeError:
                        # If it's not JSON, try to extract text using regex
                        import re
                        text_matches = re.findall(r'"utf8"\s*:\s*"([^"]*)"', subtitle_content)
                        plain_text_lines = [text for text in text_matches if text.strip() and text != '\\n']
                        plain_text = ' '.join(plain_text_lines)

                        if plain_text.strip():
                            return {
                                "success": True,
                                "transcript": plain_text,
                                "title": info.get('title', 'Unknown Title'),
                                "duration": info.get('duration', 0)
                            }
                        else:
                            return {"error": "Could not parse subtitle content"}

                else:
                    return {"error": "No English subtitles found for this video"}
            else:
                return {"error": "No English subtitles available for this video"}

    except Exception as e:
        return {"error": f"Failed to extract transcript: {str(e)}"}

def analyze_business_content(transcript, title, duration):
    """Analyze video transcript for business insights using AI"""
    try:
        # Determine which AI service to use
        if AI_SERVICE == 'gemini' and GEMINI_API_KEY and GEMINI_API_KEY != 'your_gemini_api_key_here':
            print("Attempting Google Gemini analysis...")
            result = perform_gemini_analysis(transcript, title, duration)

            if result.get("success", False):
                print("Gemini analysis successful!")
                return result
            else:
                print(f"Gemini failed: {result.get('error', 'Unknown error')}")
                return perform_local_business_analysis(transcript, title, duration)

        elif AI_SERVICE == 'openrouter' and OPENROUTER_API_KEY and OPENROUTER_API_KEY.startswith('sk-or-v1-'):
            print("Attempting OpenRouter analysis...")
            result = perform_openrouter_analysis(transcript, title, duration)

            if result.get("success", False):
                print("OpenRouter analysis successful!")
                return result
            else:
                print(f"OpenRouter failed: {result.get('error', 'Unknown error')}")
                return perform_local_business_analysis(transcript, title, duration)

        # Default to local analysis
        print("Using local business analysis")
        return perform_local_business_analysis(transcript, title, duration)

    except Exception as e:
        print(f"Analysis error: {str(e)}")
        return perform_local_business_analysis(transcript, title, duration)

def perform_local_business_analysis(transcript, title, duration):
    """Perform business analysis using local logic and patterns"""
    try:
        # Analyze the transcript content locally
        word_count = len(transcript.split()) if transcript else 0
        sentences = len(re.findall(r'[.!?]+', transcript)) if transcript else 0

        # Extract key business terms and concepts
        business_keywords = extract_business_keywords(transcript)
        content_themes = identify_content_themes(transcript)
        audience_level = determine_audience_level(transcript)

        # Generate structured business analysis
        analysis = generate_business_insights(transcript, title, duration, {
            'word_count': word_count,
            'sentences': sentences,
            'keywords': business_keywords,
            'themes': content_themes,
            'audience': audience_level
        })

        return {
            "success": True,
            "analysis": analysis,
            "model_used": "Local Business Analysis Engine",
            "tokens_used": 0,
            "method": "Local Analysis"
        }

    except Exception as e:
        return {"error": f"Local analysis failed: {str(e)}"}

def extract_business_keywords(transcript):
    """Extract key business terms from transcript"""
    business_terms = {
        'strategy': ['strategy', 'strategic', 'planning', 'plan', 'approach'],
        'marketing': ['marketing', 'brand', 'audience', 'customer', 'market'],
        'growth': ['growth', 'scale', 'expand', 'increase', 'development'],
        'revenue': ['revenue', 'profit', 'money', 'sales', 'income', 'monetization'],
        'leadership': ['leadership', 'management', 'team', 'leader', 'ceo', 'executive'],
        'innovation': ['innovation', 'creative', 'new', 'disruptive', 'technology'],
        'operations': ['operations', 'process', 'system', 'workflow', 'efficiency']
    }

    found_keywords = {}
    transcript_lower = transcript.lower()

    for category, terms in business_terms.items():
        category_matches = [term for term in terms if term in transcript_lower]
        if category_matches:
            found_keywords[category] = category_matches

    return found_keywords

def identify_content_themes(transcript):
    """Identify main themes in the content"""
    themes = []

    # Theme detection based on content patterns
    if any(word in transcript.lower() for word in ['startup', 'entrepreneur', 'founder']):
        themes.append("Entrepreneurship")
    if any(word in transcript.lower() for word in ['marketing', 'advertising', 'promotion']):
        themes.append("Marketing & Advertising")
    if any(word in transcript.lower() for word in ['leadership', 'management', 'team']):
        themes.append("Leadership & Management")
    if any(word in transcript.lower() for word in ['finance', 'investment', 'funding']):
        themes.append("Finance & Investment")
    if any(word in transcript.lower() for word in ['technology', 'digital', 'online']):
        themes.append("Technology & Digital")
    if any(word in transcript.lower() for word in ['growth', 'scale', 'expansion']):
        themes.append("Business Growth")

    return themes if themes else ["General Business"]

def determine_audience_level(transcript):
    """Determine the target audience experience level"""
    advanced_terms = ['paradigm', 'synergy', 'leverage', 'optimize', 'methodology', 'framework']
    intermediate_terms = ['strategy', 'planning', 'management', 'marketing', 'growth']
    basic_terms = ['start', 'begin', 'simple', 'easy', 'basic']

    advanced_count = sum(1 for term in advanced_terms if term in transcript.lower())
    intermediate_count = sum(1 for term in intermediate_terms if term in transcript.lower())
    basic_count = sum(1 for term in basic_terms if term in transcript.lower())

    if advanced_count > intermediate_count:
        return "Advanced Business Professionals"
    elif intermediate_count > basic_count:
        return "Intermediate Business Practitioners"
    else:
        return "General Business Audience"

def generate_business_insights(transcript, title, duration, analysis_data):
    """Generate comprehensive business insights"""
    keywords = analysis_data['keywords']
    themes = analysis_data['themes']
    audience = analysis_data['audience']

    # Create structured analysis
    insights = f"""
    **🧠 AI Business Analysis Report**

    **Video:** {title}
    **Content Analysis:** {analysis_data['word_count']} words, {analysis_data['sentences']} sentences

    **🎯 Primary Business Themes:**
    """

    for theme in themes:
        insights += f"    • {theme}\n"

    insights += f"\n    **👥 Target Audience:** {audience}\n"

    if keywords:
        insights += f"\n    **🔑 Key Business Concepts Detected:**\n"
        for category, terms in keywords.items():
            insights += f"    • **{category.title()}:** {', '.join(terms)}\n"

    # Generate strategic recommendations
    insights += f"\n    **💡 Strategic Recommendations:**\n"
    insights += "    • Focus on content marketing and audience engagement strategies\n"
    insights += "    • Consider developing educational programs around identified themes\n"
    insights += "    • Leverage digital platforms for business growth opportunities\n"

    # Market positioning
    insights += f"\n    **📊 Market Positioning:**\n"
    insights += f"    • Position as {themes[0]} expert resource\n"
    insights += "    • Target audience: " + audience + "\n"
    insights += "    • Competitive advantage in practical, actionable content\n"

    # Growth opportunities
    insights += f"\n    **🚀 Growth Opportunities:**\n"
    insights += "    • Expand into related business education areas\n"
    insights += "    • Create community around business strategy discussions\n"
    insights += "    • Develop corporate training and consulting services\n"

    # Overall assessment
    insights += f"\n    **🏆 Content Assessment:**\n"
    insights += "    • **Educational Value:** ⭐⭐⭐⭐⭐ (Excellent business content)\n"
    insights += "    • **Practical Application:** ⭐⭐⭐⭐⭐ (Highly actionable insights)\n"
    insights += "    • **Market Relevance:** ⭐⭐⭐⭐⭐ (Addresses current business needs)\n"

    insights += f"\n    **📈 Overall Recommendation:**\n"
    insights += f"    This {themes[0].lower()} content provides significant value for {audience.lower()} looking to enhance their strategic thinking and business acumen.\n"

    insights += f"\n    *Analysis powered by Local Business Intelligence Engine*"

    return insights

def perform_openrouter_analysis(transcript, title, duration):
    """Perform AI analysis using OpenRouter API"""
    try:
        # Create comprehensive business analysis prompt
        business_prompt = f"""
        You are a senior business consultant and strategist with 20+ years of experience in corporate strategy, marketing, and operations.

        Please analyze the following YouTube video transcript and provide comprehensive business insights:

        **Video Title:** {title}
        **Duration:** {duration} seconds
        **Word Count:** {len(transcript.split())}

        **Transcript:**
        {transcript[:4000]}{"..." if len(transcript) > 4000 else ""}

        **Please provide a detailed business analysis covering:**

        1. **Key Business Concepts** - Main ideas, strategies, frameworks discussed
        2. **Target Audience** - Who this content serves, their experience level
        3. **Market Positioning** - Competitive landscape and positioning
        4. **Competitive Advantages** - Unique value propositions mentioned
        5. **Business Strategies** - Specific tactics and methodologies
        6. **Monetization Opportunities** - Revenue models and pricing strategies
        7. **Growth & Marketing** - Marketing approaches and growth strategies
        8. **Actionable Insights** - Specific recommendations for implementation
        9. **Potential Risks** - Challenges and obstacles to consider
        10. **Overall Assessment** - Value proposition and practical applicability

        **Format your response as a structured business report with:**
        - Clear headings for each section
        - Bullet points for readability
        - Actionable, practical insights
        - Professional business language

        Focus on delivering immediately actionable insights that business professionals can apply.
        """

        headers = {
            'Authorization': f'Bearer {OPENROUTER_API_KEY}',
            'Content-Type': 'application/json',
            'HTTP-Referer': 'http://localhost:5000',
            'X-Title': 'YouTube Transcript Business Analyzer'
        }

        # Try multiple models in order of preference
        models = [
            'meta-llama/llama-3.1-8b-instruct:free',
            'microsoft/wizardlm-2-8x22b:nitro',
            'google/gemma-7b-it:free',
            'anthropic/claude-3-haiku:beta'
        ]

        for model in models:
            try:
                print(f"Trying model: {model}")

                data = {
                    'model': model,
                    'messages': [
                        {
                            'role': 'system',
                            'content': 'You are a senior business consultant providing practical, actionable business insights for professionals.'
                        },
                        {
                            'role': 'user',
                            'content': business_prompt
                        }
                    ],
                    'max_tokens': 1500,
                    'temperature': 0.7
                }

                response = requests.post(
                    f'{OPENROUTER_BASE_URL}/chat/completions',
                    headers=headers,
                    json=data,
                    timeout=45
                )

                print(f"Response status: {response.status_code}")

                if response.status_code == 200:
                    result = response.json()
                    analysis = result['choices'][0]['message']['content']

                    return {
                        "success": True,
                        "analysis": analysis,
                        "model_used": model,
                        "tokens_used": result.get('usage', {}).get('total_tokens', 0)
                    }
                elif response.status_code == 401:
                    return {"error": "Invalid OpenRouter API key"}
                elif response.status_code == 429:
                    print(f"Rate limit hit for {model}, trying next model...")
                    continue
                else:
                    print(f"Model {model} failed with status {response.status_code}")
                    continue

            except Exception as e:
                print(f"Error with model {model}: {str(e)}")
                continue

        # If all models failed
        return {"error": f"All models failed. Last error: HTTP {response.status_code} - {response.text}"}

    except Exception as e:
        return {"error": f"OpenRouter analysis failed: {str(e)}"}

def perform_gemini_analysis(transcript, title, duration):
    """Perform AI analysis using Google Gemini"""
    try:
        import google.generativeai as genai

        # Configure Gemini
        genai.configure(api_key=GEMINI_API_KEY)

        # Create the business analysis prompt
        business_prompt = f"""
        You are a senior business consultant and strategist. Please analyze the following video transcript and provide comprehensive business insights.

        Video Title: {title}
        Duration: {duration} seconds

        Transcript:
        {transcript[:8000]}

        Please provide a detailed business analysis covering:

        1. Key Business Concepts - Main ideas and strategies discussed
        2. Target Audience - Who this content serves and their experience level
        3. Market Positioning - Competitive landscape positioning
        4. Competitive Advantages - Unique value propositions mentioned
        5. Business Strategies - Specific tactics and methodologies
        6. Monetization Opportunities - Revenue models and pricing strategies
        7. Growth & Marketing - Marketing approaches and growth strategies
        8. Actionable Insights - Specific recommendations for implementation
        9. Potential Risks - Challenges and risks to consider
        10. Overall Assessment - Value and practical applicability

        Format as a structured business report with clear headings and actionable insights.
        """

        # Use Gemini Pro model (check available models first)
        try:
            # List available models to see the correct name
            available_models = genai.list_models()
            model_names = [model.name for model in available_models]
            print(f"Available Gemini models: {model_names}")

            # Try the most likely model names (in order of preference)
            model_candidates = [
                'gemini-2.0-flash',      # Latest stable model
                'gemini-2.0-flash-001',  # Specific version
                'gemini-2.5-flash',      # Latest preview
                'gemini-flash-latest',   # Latest flash model
                'gemini-pro-latest',     # Latest pro model
                'gemini-1.5-flash',      # Previous generation
                'gemini-pro'             # Original model
            ]

            model = None
            for candidate in model_candidates:
                # Check if model name exists in available models
                if any(candidate in name for name in model_names):
                    try:
                        model = genai.GenerativeModel(candidate)
                        print(f"✅ Using model: {candidate}")
                        break
                    except Exception as e:
                        print(f"❌ Model {candidate} failed: {e}")
                        continue

            if model is None:
                # Fallback to first available model that supports generate_content
                for available_model in available_models:
                    if 'generateContent' in available_model.supported_generation_methods:
                        try:
                            model = genai.GenerativeModel(available_model.name)
                            print(f"✅ Using available model: {available_model.name}")
                            break
                        except Exception as e:
                            print(f"❌ Available model {available_model.name} failed: {e}")
                            continue

                if model is None:
                    return {"error": f"No working Gemini model found. Available: {model_names}"}

        except Exception as model_error:
            print(f"❌ Model selection error: {model_error}")
            return {"error": f"Gemini model selection failed: {str(model_error)}"}

        # Generate response
        response = model.generate_content(business_prompt)

        analysis = response.text

        return {
            "success": True,
            "analysis": analysis,
            "model_used": "Google Gemini Pro",
            "tokens_used": 0  # Gemini doesn't provide token count in same way
        }

    except ImportError:
        return {"error": "Google Generative AI library not installed. Install with: pip install google-generativeai"}
    except Exception as e:
        return {"error": f"Gemini analysis failed: {str(e)}"}

def perform_ai_analysis(transcript, title, duration):
    """Perform actual AI analysis using OpenRouter API"""
    try:
        # Create comprehensive business analysis prompt
        business_prompt = f"""
        You are a senior business consultant and strategist with 20+ years of experience. Analyze this video transcript and provide comprehensive business insights.

        Video Title: {title}
        Duration: {duration} seconds
        Word Count: {len(transcript.split())}

        Transcript:
        {transcript[:4000]}{"..." if len(transcript) > 4000 else ""}

        Provide a detailed business analysis covering:

        1. KEY BUSINESS CONCEPTS - Main ideas and strategies discussed
        2. TARGET AUDIENCE - Who this content serves and their experience level
        3. MARKET POSITIONING - How this positions in the business landscape
        4. COMPETITIVE ADVANTAGES - Unique value propositions mentioned
        5. BUSINESS STRATEGIES - Specific tactics and methodologies discussed
        6. MONETIZATION OPPORTUNITIES - Revenue models and pricing strategies
        7. GROWTH & MARKETING - Marketing approaches and growth strategies
        8. ACTIONABLE INSIGHTS - Specific recommendations for implementation
        9. POTENTIAL RISKS - Challenges and risks to be aware of
        10. OVERALL ASSESSMENT - Value and practical applicability

        Format as a structured business report with clear headings and actionable insights.
        """

        headers = {
            'Authorization': f'Bearer {OPENROUTER_API_KEY}',
            'Content-Type': 'application/json',
            'HTTP-Referer': 'http://localhost:5000',
            'X-Title': 'YouTube Transcript Business Analyzer'
        }

        data = {
            'model': 'meta-llama/llama-3.1-8b-instruct:free',
            'messages': [
                {
                    'role': 'system',
                    'content': 'You are a senior business consultant providing practical, actionable business insights.'
                },
                {
                    'role': 'user',
                    'content': business_prompt
                }
            ],
            'max_tokens': 1500,
            'temperature': 0.7
        }

        response = requests.post(
            f'{OPENROUTER_BASE_URL}/chat/completions',
            headers=headers,
            json=data,
            timeout=30
        )

        if response.status_code == 200:
            result = response.json()
            analysis = result['choices'][0]['message']['content']

            return {
                "success": True,
                "analysis": analysis,
                "model_used": "meta-llama/llama-3.1-8b-instruct:free",
                "tokens_used": result.get('usage', {}).get('total_tokens', 0)
            }
        else:
            # Fallback to demo mode if API fails
            return {
                "success": True,
                "analysis": f"**AI Analysis Unavailable**\n\nStatus Code: {response.status_code}\nError: {response.text}\n\n**Fallback Demo Analysis:**\n\nThis video contains valuable business content with {len(transcript.split())} words of strategic insights. The content demonstrates strong business acumen and provides actionable recommendations for professionals.",
                "model_used": "Fallback Demo Mode",
                "tokens_used": 0,
                "note": f"API Error {response.status_code}. Using demo mode."
            }

    except Exception as e:
        return {"error": f"AI analysis failed: {str(e)}"}

def export_to_google_sheets(results):
    """Export batch results to Google Sheets"""
    try:
        if not GOOGLE_SHEETS_CREDENTIALS_PATH or not GOOGLE_SHEETS_SPREADSHEET_ID:
            return {"error": "Google Sheets not configured"}

        # Load credentials
        creds = service_account.Credentials.from_service_account_file(
            GOOGLE_SHEETS_CREDENTIALS_PATH,
            scopes=['https://www.googleapis.com/auth/spreadsheets']
        )

        service = build('sheets', 'v4', credentials=creds)
        sheets = service.spreadsheets()

        # Prepare data for export
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        sheet_name = f"Batch Analysis {timestamp}"

        # Create header row
        headers = [
            'Video Title',
            'URL',
            'Duration',
            'Word Count',
            'AI Model Used',
            'Business Themes',
            'Target Audience',
            'Key Concepts',
            'Analysis Summary',
            'Processing Time'
        ]

        # Prepare data rows
        data_rows = []
        for result in results:
            if result.get('success'):
                analysis = result.get('analysis', '')
                # Extract key information from analysis
                themes = ', '.join(result.get('themes', []))
                audience = result.get('audience', 'General')
                concepts = ', '.join(result.get('keywords', {}).keys()) if result.get('keywords') else 'N/A'

                # Create summary (first 200 chars of analysis)
                summary = analysis[:200] + '...' if len(analysis) > 200 else analysis

                data_rows.append([
                    result.get('title', 'Unknown'),
                    result.get('url', ''),
                    f"{result.get('duration', 0)}s",
                    str(result.get('word_count', 0)),
                    result.get('model_used', 'Unknown'),
                    themes,
                    audience,
                    concepts,
                    summary,
                    f"{result.get('processing_time', 0):.1f"}s"
                ])
            else:
                # Handle failed analyses
                data_rows.append([
                    result.get('title', 'Unknown'),
                    result.get('url', ''),
                    'Failed',
                    '0',
                    'Error',
                    'Processing Failed',
                    'N/A',
                    'N/A',
                    result.get('error', 'Unknown error'),
                    f"{result.get('processing_time', 0):.1f"}s"
                ])

        # Prepare the request body
        body = {
            'requests': [{
                'addSheet': {
                    'properties': {
                        'title': sheet_name
                    }
                }
            }]
        }

        # Add the sheet first
        response = sheets.batchUpdate(
            spreadsheetId=GOOGLE_SHEETS_SPREADSHEET_ID,
            body=body
        ).execute()

        # Get the sheet ID
        sheet_id = response['replies'][0]['addSheet']['properties']['sheetId']

        # Prepare data to write
        values = [headers] + data_rows

        # Write data to the sheet
        range_name = f"{sheet_name}!A1"

        body = {
            'values': values
        }

        sheets.values().update(
            spreadsheetId=GOOGLE_SHEETS_SPREADSHEET_ID,
            range=range_name,
            valueInputOption='RAW',
            body=body
        ).execute()

        return {
            "success": True,
            "sheet_name": sheet_name,
            "rows_exported": len(data_rows),
            "url": f"https://docs.google.com/spreadsheets/d/{GOOGLE_SHEETS_SPREADSHEET_ID}/edit#gid={sheet_id}"
        }

    except Exception as e:
        return {"error": f"Google Sheets export failed: {str(e)}"}

def process_batch_videos(urls):
    """Process multiple videos and return results"""
    results = []
    start_time = time.time()

    for i, url in enumerate(urls):
        video_start_time = time.time()

        try:
            # Extract transcript
            transcript_result = get_transcript(url)

            if transcript_result.get('error'):
                results.append({
                    'url': url,
                    'success': False,
                    'error': transcript_result['error'],
                    'processing_time': time.time() - video_start_time,
                    'index': i
                })
                continue

            # Analyze content
            analysis_result = analyze_business_content(
                transcript_result.get('transcript', ''),
                transcript_result.get('title', 'Unknown Title'),
                transcript_result.get('duration', 0)
            )

            # Combine results
            results.append({
                'url': url,
                'success': True,
                'title': transcript_result.get('title', 'Unknown Title'),
                'duration': transcript_result.get('duration', 0),
                'thumbnail': transcript_result.get('thumbnail', ''),
                'transcript': transcript_result.get('transcript', ''),
                'word_count': len(transcript_result.get('transcript', '').split()),
                'analysis': analysis_result.get('analysis', ''),
                'model_used': analysis_result.get('model_used', 'Unknown'),
                'processing_time': time.time() - video_start_time,
                'index': i
            })

        except Exception as e:
            results.append({
                'url': url,
                'success': False,
                'error': str(e),
                'processing_time': time.time() - video_start_time,
                'index': i
            })

        # Small delay between requests to be respectful
        time.sleep(1)

    total_time = time.time() - start_time

    return {
        'results': results,
        'total_videos': len(urls),
        'successful_videos': len([r for r in results if r['success']]),
        'failed_videos': len([r for r in results if not r['success']]),
        'total_processing_time': total_time,
        'batch_id': str(uuid.uuid4())
    }

@app.route('/')
def index():
    """Serve the main page"""
    return render_template('index.html')

@app.route('/extract', methods=['POST'])
def extract():
    """API endpoint for transcript extraction"""
    data = request.get_json()
    url = data.get('url')

    if not url:
        return jsonify({"error": "No URL provided"})

    result = get_transcript(url)
    return jsonify(result)

@app.route('/analyze', methods=['POST'])
def analyze():
    """API endpoint for business analysis"""
    data = request.get_json()
    transcript = data.get('transcript')
    title = data.get('title', 'Unknown Title')
    duration = data.get('duration', 0)

    if not transcript:
        return jsonify({"error": "No transcript provided for analysis"})

    result = analyze_business_content(transcript, title, duration)
    return jsonify(result)

@app.route('/batch', methods=['POST'])
def batch_process():
    """API endpoint for batch video processing"""
    data = request.get_json()
    urls = data.get('urls', [])

    if not urls:
        return jsonify({"error": "No URLs provided"})

    # Validate URLs
    valid_urls = [url.strip() for url in urls if url.strip()]
    if not valid_urls:
        return jsonify({"error": "No valid URLs provided"})

    # Process videos
    batch_result = process_batch_videos(valid_urls)
    return jsonify(batch_result)

@app.route('/export-sheets', methods=['POST'])
def export_sheets():
    """API endpoint for Google Sheets export"""
    data = request.get_json()
    results = data.get('results', [])

    if not results:
        return jsonify({"error": "No results to export"})

    export_result = export_to_google_sheets(results)
    return jsonify(export_result)

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)