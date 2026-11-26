
from dotenv import load_dotenv
from langchain_community.document_loaders import TextLoader
from langchain_core.prompts import ChatPromptTemplate
from langchain_groq import ChatGroq

# Load environment variables
load_dotenv()

# Load text document
data = TextLoader("document loaders/notes.txt")

docs = data.load()

# Create prompt template
template = ChatPromptTemplate.from_messages(
    [
        ("system", "You are an AI assistant that summarizes the given text."),
        ("human", "{data}")
    ]
)

# Initialize ChatGroq model
model = ChatGroq(
    model="openai/gpt-oss-120b",
    temperature=0
)

# Format prompt
prompt = template.format_prompt(
    data=docs[0].page_content
)

# Invoke model
result = model.invoke(prompt)

# Print summary
print(result.content)

# Other useful commands:
# print(docs[0].page_content)
# print(len(docs))


