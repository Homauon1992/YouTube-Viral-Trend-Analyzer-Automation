🚀 YouTube Viral Trend Analyzer & Scraper 🚀

# This professional Python automation tool is designed to identify and analyze viral content on YouTube by calculating real-time engagement metrics. It transforms raw video data into actionable insights for content creators and digital marketers.

✨ Key Features
+ Dynamic Web Scraping: Leverages Selenium to handle YouTube's infinite scrolling and JavaScript-heavy elements.

+ Engagement Rate Calculation: Custom algorithm to identify "viral" potential by analyzing the ratio of likes and comments to total views.

+ Automated Data Pipeline: Cleans and exports raw data into a structured viral_trends.csv using Pandas.

+ Professional Observability: Integrated with Loguru for color-coded terminal logging and real-time execution monitoring.

+ Stealth Execution: Includes randomized delays and custom user-agent headers to mimic human browsing behavior.

🛠️ Tech Stack
- Language: Python 3.10+
- Automation: Selenium WebDriver
- Data Analysis: Pandas
- Logging: Loguru
- Parsing: BeautifulSoup4

📥 Installation & Setup
✨ Clone the repository:
## git clone https://github.com/Homauon1992/YouTube-Viral-Trend-Analyzer.git

✨ Install dependencies:
## pip install selenium pandas loguru beautifulsoup4

Drivers: Ensure you have the corresponding ChromeDriver installed for your Chrome version.

🚀 Usage
Simply run the main script to start the trend discovery process:
## python trend_finder.py

📊 Sample Output
The tool generates a detailed report (viral_trends.csv) including:
+ Video Title and URL
+ View Count
+ Likes & Comments
+ Calculated Engagement Score